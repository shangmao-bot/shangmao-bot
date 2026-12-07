"""本地经营工作台命令。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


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


def _run_ontology_cmd(
    args: argparse.Namespace, folder: Path, parser: argparse.ArgumentParser
) -> int:
    from shangmao.db.session import STAFF_ROLES, owner_session, rls_session
    from shangmao.instance import events_log_path
    from shangmao.ontology.attribution import fact_attribution, tag_fact_products
    from shangmao.ontology.event_log import (
        OntologyEvent,
        export_snapshot,
        load_events,
        rebuild_projection,
        record_and_apply,
    )
    from shangmao.ontology.importer import import_ontology_table
    from shangmao.ontology.inspect import inspect_ontology
    from shangmao.ontology.links import (
        confirm_instance,
        confirm_rule,
        discover_candidates,
        preview_rule,
        reject_candidate,
        revoke_rule,
    )
    from shangmao.ontology.lint import lint_ontology
    from shangmao.ontology.pack_resolver import migrate_catalog_to_events
    from shangmao.ontology.quarantine import replay_quarantine
    from shangmao.ontology.registry import load_core_ontology

    cmd = args.ont_command
    role = getattr(args, "role", "boss")
    if cmd != "attribute" and role not in STAFF_ROLES:
        parser.exit(2, "本体诊断与管理命令仅限管理岗（boss/finance/ops/scm/admin）调用\n")

    log_path = events_log_path(folder)
    if cmd == "inspect":
        with rls_session(args.tenant, getattr(args, "user", "owner"), role) as session:
            rep = inspect_ontology(session, args.tenant, role=role)
        if args.json:
            print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(
                f"租户 {rep.tenant_id} ｜ 历史天数 {rep.history_days}"
                f" ｜ 挂起 {rep.quarantine_pending_rows} 行"
            )
            if rep.quarantine_samples:
                anchors = [
                    (
                        f"{s.get('doc_no') or s['natural_doc_key']}/"
                        f"{s.get('source_sku') or s['table_name']}({s['reason_code']})"
                    )
                    for s in rep.quarantine_samples[:3]
                ]
                print(f"  挂起样本：{'；'.join(anchors)}")
            for sc in rep.scenarios:
                print(f"  [{sc.status}] {sc.key}: {sc.title}")
            for act in rep.next_actions:
                print(f"  -> {act}")
        return 0

    if cmd == "lint":
        connectors_dir = folder / "connectors"
        mpaths = list(connectors_dir.glob("*.yaml")) if connectors_dir.is_dir() else []
        if args.mapping:
            mpaths.append(args.mapping)
        with rls_session(args.tenant, getattr(args, "user", "owner"), role) as session:
            lrep = lint_ontology(
                session,
                args.tenant,
                role=role,
                mapping_paths=mpaths,
                source_system=args.source_system,
            )
        for w in lrep.warnings:
            print(f"WARN  {w}")
        for err in lrep.errors:
            print(f"ERR   {err}")
        return 0 if lrep.ok else 2

    if cmd == "import":
        try:
            with owner_session() as session:
                cnt = import_ontology_table(
                    args.kind,
                    args.file,
                    log_path,
                    session,
                    args.tenant,
                    actor=args.actor,
                    evidence=args.evidence,
                    source_system=args.source_system,
                    dim_key=args.dim_key,
                    sheet=args.sheet,
                )
            print(
                json.dumps({"imported_events": cnt, "log": str(log_path)}, ensure_ascii=False)
            )
            return 0
        except (OSError, ValueError) as exc:
            parser.exit(2, f"{exc}\n")

    if cmd == "rebuild":
        events = load_events(log_path, tenant_id=args.tenant)
        with owner_session() as session:
            cnt = rebuild_projection(
                session, args.tenant, events, force=bool(getattr(args, "force", False))
            )
        print(json.dumps({"rebuilt_events": cnt}, ensure_ascii=False))
        return 0

    if cmd == "import-events-to-pg":
        from shangmao.ontology.event_store import import_jsonl_events_to_pg

        with owner_session() as session:
            imp_summary = import_jsonl_events_to_pg(session, args.tenant, log_path)
        print(json.dumps(imp_summary, ensure_ascii=False))
        return 0

    if cmd == "rebuild-pg":
        from shangmao.ontology.event_store import rebuild_from_pg_events

        with owner_session() as session:
            cnt = rebuild_from_pg_events(
                session,
                args.tenant,
                force_empty_rebuild=bool(getattr(args, "force_empty_rebuild", False)),
            )
        print(json.dumps({"rebuilt_pg_events": cnt}, ensure_ascii=False))
        return 0

    if cmd == "export-events":
        from shangmao.ontology.event_store import export_events_jsonl

        with rls_session(args.tenant, getattr(args, "user", "owner"), role) as session:
            cnt = export_events_jsonl(
                session,
                args.tenant,
                args.out_file,
                overwrite=bool(getattr(args, "overwrite", False)),
            )
        print(
            json.dumps(
                {"exported_events": cnt, "out_file": str(args.out_file)}, ensure_ascii=False
            )
        )
        return 0

    if cmd == "preview-assignment-backfill":
        from shangmao.ontology.event_store import preview_assignment_backfill

        with rls_session(args.tenant, getattr(args, "user", "owner"), role) as session:
            preview = preview_assignment_backfill(session, args.tenant)
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    if cmd == "sync-roles":
        from shangmao.ontology.event_store import sync_role_ontologies_to_pg

        with rls_session(args.tenant, getattr(args, "user", "owner"), role) as session:
            emitted = sync_role_ontologies_to_pg(
                session, args.tenant, actor=getattr(args, "actor", "owner")
            )
        print(json.dumps({"synced_role_events": len(emitted)}, ensure_ascii=False))
        return 0

    if cmd == "replay-quarantine":
        with owner_session() as session:
            summary = replay_quarantine(session, args.tenant, on_frozen=args.on_frozen)
        print(
            json.dumps(
                {
                    "resolved": summary.resolved_count,
                    "still_pending": summary.still_pending_count,
                    "frozen_disclosures": len(summary.disclosures),
                },
                ensure_ascii=False,
            )
        )
        return 0

    if cmd == "export":
        with rls_session(args.tenant, "owner", role) as session:
            written = export_snapshot(session, args.tenant, args.out_dir)
        print(json.dumps({"exported": [str(p) for p in written]}, ensure_ascii=False))
        return 0

    if cmd == "migrate-catalog":
        with owner_session() as session:
            res = migrate_catalog_to_events(
                session,
                args.mapping_path,
                log_path,
                tenant_id=args.tenant,
                source_system=args.source_system,
                actor=args.actor,
            )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if cmd == "concept" and args.concept_action == "set":
        val: Any = json.loads(args.json_value)
        ev = OntologyEvent(
            tenant_id=args.tenant,
            event_type="DEFINE_CONCEPT_PARAM",
            actor=args.actor,
            evidence_ref=args.evidence,
            payload={
                "concept_key": args.concept_key,
                "param_key": args.param_key,
                "param_value": val,
                "scope_filter": args.scope,
            },
        )
        with owner_session() as session:
            record_and_apply(session, log_path, ev)
        print(json.dumps({"status": "ok", "concept": args.concept_key}, ensure_ascii=False))
        return 0

    if cmd == "scenario":
        core = load_core_ontology()
        if args.template_id not in core.scenarios:
            parser.exit(2, f"未注册的场景模板: {args.template_id}\n")
        spec = core.scenarios[args.template_id]
        ev_type = "ENABLE_SCENARIO" if args.scenario_action == "enable" else "DISABLE_SCENARIO"
        ev = OntologyEvent(
            tenant_id=args.tenant,
            event_type=ev_type,
            actor=args.actor,
            evidence_ref="工作台场景配置",
            payload={
                "template_id": args.template_id,
                "title": args.title or spec.title,
                "params": json.loads(args.params),
            },
        )
        with owner_session() as session:
            record_and_apply(session, log_path, ev)
        print(json.dumps({"status": "ok", "scenario": args.template_id}, ensure_ascii=False))
        return 0

    if cmd == "discover":
        with rls_session(args.tenant, getattr(args, "user", "owner"), role) as session:
            drep = discover_candidates(
                session, args.tenant, role=role, focus=args.focus, limit=args.limit
            )
        if args.json:
            print(json.dumps(drep.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(
                f"租户 {drep.tenant_id} ｜ 规则候选 {len(drep.rule_candidates)} 组"
                f" ｜ 实例例外 {len(drep.instance_exceptions)} 条"
                f" ｜ 待映射主体 {len(drep.unmapped_parties)} 条"
            )
            for rc in drep.rule_candidates:
                print(
                    f"  [RULE] {rc.title} ({rc.matched_count} 命中 / {rc.conflict_count} 冲突,"
                    f" id={rc.suggested_rule_id})"
                )
            for ex in drep.instance_exceptions:
                print(f"  [EX]   {ex.link_type}: {ex.reason} (fp={ex.fingerprint[:12]})")
            for q in drep.quarantine_summary:
                print(f"  [QUA]  {q['reason_code']}: {q['row_count']} 行 / {q['amount_cents']} 分")
                for qr in q.get("rows", [])[:3]:
                    prev = qr.get("raw_preview") or {}
                    anchor = prev.get("doc_no") or qr["natural_doc_key"]
                    sku = prev.get("source_sku") or prev.get("sku") or qr["table_name"]
                    print(f"         - {anchor} / {sku} ({qr['reason_detail']})")
        return 0

    if cmd == "preview-rule":
        spec_dict = json.loads(args.rule_spec)
        with rls_session(args.tenant, getattr(args, "user", "owner"), role) as session:
            pv = preview_rule(
                session, args.tenant, spec_dict, role=role, sample_size=args.sample_size
            )
        print(json.dumps(pv.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if cmd == "confirm-rule":
        if args.rule_spec is not None:
            rule_id: str | None = args.rule_id_or_spec
            spec_raw = args.rule_spec
        else:
            rule_id = args.explicit_rule_id
            spec_raw = args.rule_id_or_spec
        try:
            spec_dict = json.loads(spec_raw)
        except json.JSONDecodeError as exc:
            parser.exit(2, f"规则 JSON 格式有误: {exc}\n")
        try:
            with owner_session() as session:
                cres = confirm_rule(
                    session,
                    log_path,
                    args.tenant,
                    rule_id,
                    spec_dict,
                    role=role,
                    actor=args.by,
                    evidence=args.evidence,
                )
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        print(
            json.dumps(
                {
                    "rule_id": cres.rule_id,
                    "rule_version": cres.rule_version,
                    "link_type": cres.link_type,
                    "confirmed_count": cres.confirmed_count,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if cmd == "revoke-rule":
        try:
            with owner_session() as session:
                rev_cnt = revoke_rule(
                    session,
                    log_path,
                    args.tenant,
                    args.rule_id,
                    role=role,
                    actor=args.by,
                    reason=args.reason,
                    rule_version=args.rule_version,
                )
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        print(
            json.dumps({"rule_id": args.rule_id, "revoked_links": rev_cnt}, ensure_ascii=False)
        )
        return 0

    if cmd == "confirm":
        payload_dict = json.loads(args.payload_json)
        with owner_session() as session:
            lk = confirm_instance(
                session,
                log_path,
                args.tenant,
                args.link_type,
                payload_dict,
                role=role,
                actor=args.by,
                evidence=args.evidence,
            )
        print(json.dumps({"link_key": lk, "status": "confirmed_by_instance"}, ensure_ascii=False))
        return 0

    if cmd == "reject":
        with owner_session() as session:
            fp = reject_candidate(
                session,
                log_path,
                args.tenant,
                args.link_type,
                args.from_key,
                args.to_key,
                args.basis,
                role=role,
                actor=args.by,
                reason=args.reason,
            )
        print(json.dumps({"fingerprint": fp, "status": "rejected"}, ensure_ascii=False))
        return 0

    if cmd == "attribute":
        cur_ps, cur_pe = args.current.split(":", 1)
        base_ps, base_pe = args.baseline.split(":", 1)
        with rls_session(args.tenant, getattr(args, "user", "owner"), role) as session:
            ares = fact_attribution(
                session,
                args.tenant,
                (cur_ps, cur_pe),
                (base_ps, base_pe),
                sku=args.sku,
                dim_key=args.dim_key,
                dim_node_code=args.node,
            )
        if args.json:
            print(json.dumps(ares.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(ares.summary_text)
        return 0

    if cmd == "tag-fact":
        with owner_session() as session:
            cnt = tag_fact_products(session, args.tenant, args.fact_id, args.skus)
        print(json.dumps({"fact_id": args.fact_id, "tagged": cnt}, ensure_ascii=False))
        return 0

    return 0


def _resolve_manifest_target(target: str, folder: Path) -> Path:
    from shangmao.config import template_dir
    from shangmao.connectors.manifest import discover_connectors

    candidate = Path(target)
    if candidate.is_dir():
        manifest_path = candidate / "manifest.yaml"
        if manifest_path.is_file():
            return manifest_path
        raise ValueError(f"目录 {candidate} 下缺少 manifest.yaml")
    if candidate.is_file():
        return candidate

    discovered = discover_connectors(folder)
    if target not in discovered and folder.resolve() != template_dir().resolve():
        discovered = discover_connectors(template_dir())
    item = discovered.get(target)
    if item is None:
        raise ValueError(f"未找到连接器 {target}，请运行 smb connectors list")
    if item.kind != "manifest":
        raise ValueError(f"{target} 是旧式字段映射文件（{item.path}），不含 manifest.yaml")
    return item.path


def _run_connectors_cmd(
    args: argparse.Namespace, folder: Path, parser: argparse.ArgumentParser
) -> int:
    from shangmao.config import template_dir
    from shangmao.connectors.local_mcp_demo import (
        CaptchaRequiredError,
        login_local_demo_connector,
    )
    from shangmao.connectors.manifest import (
        discover_connectors,
        load_manifest,
        validate_manifest_file,
    )
    from shangmao.connectors.runner import run_connector
    from shangmao.db.session import owner_session
    from shangmao.demo import DEMO_TENANT

    action = getattr(args, "connectors_action", None)
    if action in (None, "list"):
        discovered = discover_connectors(folder)
        if getattr(args, "json", False):
            items = [
                {
                    "name": item.name,
                    "kind": item.kind,
                    "path": str(item.path),
                    "mode": item.manifest.mode if item.manifest else "file_import",
                    "route": item.manifest.route if item.manifest else "A",
                    "display_name": item.manifest.display_name if item.manifest else item.name,
                }
                for item in discovered.values()
            ]
            print(json.dumps(items, ensure_ascii=False, indent=2))
        else:
            for name in sorted(discovered):
                print(name, discovered[name].path)
        return 0

    if action == "validate":
        targets: list[Path] = []
        if args.target:
            try:
                targets.append(_resolve_manifest_target(args.target, folder))
            except ValueError as exc:
                parser.exit(2, f"{exc}\n")
        else:
            discovered = discover_connectors(folder)
            targets = [item.path for item in discovered.values() if item.kind == "manifest"]
            if not targets and args.config_dir is None:
                targets = [
                    item.path
                    for item in discover_connectors(template_dir()).values()
                    if item.kind == "manifest"
                ]
            if not targets:
                parser.exit(2, "未发现可校验的连接器 manifest.yaml\n")

        results: list[dict[str, Any]] = []
        has_error = False
        for path in targets:
            try:
                manifest, warnings = validate_manifest_file(path)
                results.append(
                    {
                        "connector_id": manifest.connector_id,
                        "mode": manifest.mode,
                        "route": manifest.route,
                        "path": str(path),
                        "ok": True,
                        "warnings": warnings,
                        "error": None,
                    }
                )
            except (OSError, ValueError) as exc:
                has_error = True
                results.append(
                    {
                        "connector_id": path.parent.name,
                        "mode": None,
                        "route": None,
                        "path": str(path),
                        "ok": False,
                        "warnings": [],
                        "error": str(exc),
                    }
                )
        if args.json:
            print(json.dumps(results, ensure_ascii=False, indent=2))
        else:
            for r in results:
                if r["ok"]:
                    print(f"PASS  {r['connector_id']} ({r['route']}/{r['mode']})  {r['path']}")
                    for w in r["warnings"]:
                        print(f"WARN  {w}")
                else:
                    print(f"FAIL  {r['path']}: {r['error']}")
        return 2 if has_error else 0

    if action == "login":
        try:
            manifest_path = _resolve_manifest_target(args.target, folder)
            manifest = load_manifest(manifest_path)
            if manifest.mode != "local_mcp":
                raise ValueError(
                    f"连接器 {manifest.connector_id} 为 {manifest.mode} 模式，无需本机交互登录"
                )
            status = login_local_demo_connector(
                instance_dir=folder,
                account=args.account,
                connector_id=manifest.connector_id,
                token_store_dir=manifest.security.token_store_dir,
                ttl_seconds=args.ttl,
                simulate_captcha=args.simulate_captcha,
            )
        except (CaptchaRequiredError, ValueError, RuntimeError, OSError) as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            else:
                print(f"FAIL  {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"ok": True, "token_status": status}, ensure_ascii=False, indent=2))
        else:
            print(
                f"PASS  {status['connector_id']} 已在本机换取只读令牌"
                f"（account={status['account_hint']}，有效期至 {status['expires_at']}）"
            )
        return 0

    if action == "run":
        if args.tenant == DEMO_TENANT:
            parser.exit(2, "演示租户保留给合成种子，请指定企业租户\n")
        try:
            manifest_path = _resolve_manifest_target(args.target, folder)
            manifest = load_manifest(manifest_path)
        except (OSError, ValueError) as exc:
            parser.exit(2, f"{exc}\n")

        if args.dry_run or manifest.mode == "readonly_api":
            res = run_connector(
                manifest_path,
                instance_dir=folder,
                tenant_id=args.tenant,
                source_dir=args.source_dir,
                dry_run=args.dry_run,
                quarantine_unresolved=args.quarantine_unresolved,
                selected_tables=args.table,
                source_system=args.source_system,
                include_unconfirmed_sku=args.include_unconfirmed_sku,
                session=None,
            )
        else:
            with owner_session() as session:
                res = run_connector(
                    manifest_path,
                    instance_dir=folder,
                    tenant_id=args.tenant,
                    source_dir=args.source_dir,
                    dry_run=False,
                    quarantine_unresolved=args.quarantine_unresolved,
                    selected_tables=args.table,
                    source_system=args.source_system,
                    include_unconfirmed_sku=args.include_unconfirmed_sku,
                    session=session,
                )
                if res.report.contract_status == "blocked":
                    session.rollback()
                    if isinstance(res.report.reconciliation_receipt, dict):
                        res.report.reconciliation_receipt["persisted"] = False
                        res.report.reconciliation_receipt["db_reconciliation"] = {}

        if args.report_out is not None:
            args.report_out.parent.mkdir(parents=True, exist_ok=True)
            args.report_out.write_text(
                json.dumps(res.report.to_dict(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if getattr(args, "signoff_out", None) is not None:
            from shangmao.connectors.adapters import render_finance_signoff_markdown

            args.signoff_out.parent.mkdir(parents=True, exist_ok=True)
            args.signoff_out.write_text(
                render_finance_signoff_markdown(res.report.to_dict()),
                encoding="utf-8",
            )

        if args.json:
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        else:
            src_dir_resolved = (
                res.report.reconciliation_receipt.get("source_dir")
                or (str(args.source_dir.resolve()) if args.source_dir else "-")
            )
            print(
                f"[{res.report.contract_status}] {res.report.connector_id} "
                f"dry_run={res.report.dry_run} dir={src_dir_resolved} rows={res.report.row_counts}"
            )
            if res.import_summary is not None:
                print(
                    f"BATCH batch_id={res.import_summary.batch_id} "
                    f"skipped_as_duplicate={res.import_summary.skipped_as_duplicate} "
                    f"inserted_rows={res.import_summary.rows_per_table}"
                )
            rcpt = res.report.reconciliation_receipt
            if rcpt:
                st = rcpt.get("source_totals") or {}
                dr = rcpt.get("business_date_range") or {}
                gaps = rcpt.get("coverage_and_gaps") or {}
                print(
                    f"RCPT  account={rcpt.get('account_name', 'unverified')} "
                    f"dates={dr.get('min_date')}..{dr.get('max_date')} "
                    f"integrity={st.get('integrity_status', 'unknown')} "
                    f"headers={st.get('unique_headers', '-')}"
                )
                for fr in rcpt.get("files_read") or []:
                    sh = f" sheet={fr.get('sheet_name')}" if fr.get("sheet_name") else ""
                    print(
                        f"FILE  {fr.get('file')}{sh} grain={fr.get('grain')} "
                        f"rows={fr.get('raw_row_count')} headers={fr.get('headers')}"
                    )
                if gaps.get("missing_pages"):
                    print(f"GAP   missing_pages={gaps['missing_pages']}")
                if gaps.get("missing_dates_in_period"):
                    print(f"GAP   missing_dates_in_period={gaps['missing_dates_in_period']}")
                recon = rcpt.get("db_reconciliation") or {}
                if recon:
                    pq = recon.get("pending_quarantined_rows", 0)
                    pq_part = f" pending_quarantine={pq}" if pq else ""
                    print(
                        f"RECON status={recon.get('status', 'unknown')} "
                        f"variance_rows={recon.get('variance_rows', '-')} "
                        f"reconciled={recon.get('reconciled')}{pq_part}"
                    )
            for err in res.report.blocking_errors:
                print(f"ERR   {err}")
            for warn in res.report.warnings:
                print(f"WARN  {warn}")
            for diag in res.report.source_diagnostics:
                print(f"DIAG  [{diag.get('status')}] {diag.get('source')}: {diag.get('detail')}")
            for cap in res.report.capability_disclosure:
                print(f"SCOPE {cap}")
        return 0 if res.report.allows_business_conclusions() else 2

    if action == "inventory":
        from shangmao.connectors.adapters import inspect_source_lakehouse_directory

        if args.source_dir is None:
            parser.exit(2, "inventory 需提供 --dir <导出目录>\n")
        inv = inspect_source_lakehouse_directory(
            args.source_dir,
            connector_id=args.target,
        )
        if args.tenant:
            from sqlalchemy import text

            from shangmao.db.session import owner_session

            with owner_session() as s:
                batches = s.execute(
                    text(
                        "SELECT batch_id, exporter_name, data_cutoff_at::text"
                        " FROM sync_batches WHERE tenant_id = :t ORDER BY batch_id"
                    ),
                    {"t": args.tenant},
                ).mappings().all()
                inv["db_batches"] = [dict(b) for b in batches]
        if args.json:
            print(json.dumps(inv, ensure_ascii=False, indent=2))
        else:
            print(f"DIR   {inv['source_dir']} exists={inv['exists']} files={inv['file_count']}")
            for f in inv.get("files") or []:
                print(f"FILE  {f['name']} ({f['size_bytes']}B)")
            if inv.get("missing_pages"):
                print(f"GAP   missing_pages={inv['missing_pages']}")
            if inv.get("denied_tables"):
                print(f"DENY  {inv['denied_tables']}")
            for b in inv.get("db_batches") or []:
                print(
                    f"BATCH {b['batch_id']} exporter={b['exporter_name']} "
                    f"cutoff={b['data_cutoff_at']}"
                )
        return 0

    if action == "configure":
        import shutil

        import yaml

        from shangmao.connectors.adapters import write_connector_confirmation

        try:
            src_manifest = _resolve_manifest_target(args.target, folder)
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        src_dir = src_manifest.parent
        dest_dir = folder / "connectors" / src_dir.name
        dest_dir.mkdir(parents=True, exist_ok=True)
        for child in src_dir.iterdir():
            if child.is_file():
                target_file = dest_dir / child.name
                if child.resolve() == target_file.resolve():
                    continue
                if not target_file.exists() or args.overwrite:
                    shutil.copy2(child, target_file)
        dest_manifest = dest_dir / "manifest.yaml"
        if args.verify_unit:
            raw = yaml.safe_load(dest_manifest.read_text(encoding="utf-8"))
            for out in raw.get("outputs") or []:
                if out.get("amount_unit") in ("yuan", "cents"):
                    out["amount_unit_verified"] = True
                    out["amount_unit_evidence"] = args.verify_unit
            dest_manifest.write_text(
                yaml.safe_dump(raw, allow_unicode=False, sort_keys=False),
                encoding="utf-8",
            )
        confirm_updates = {
            "account_name": getattr(args, "account", None),
            "period_rule": getattr(args, "period_rule", None),
            "status_rule": getattr(args, "status_rule", None),
            "control_total_rule": getattr(args, "control_total", None),
            "unit_evidence": args.verify_unit or None,
        }
        confirm_path: Path | None = None
        if any(v is not None for v in confirm_updates.values()):
            manifest_obj = load_manifest(dest_manifest)
            confirm_path = write_connector_confirmation(
                folder, manifest_obj.connector_id, confirm_updates
            )
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "manifest": str(dest_manifest),
                        "verified": bool(args.verify_unit),
                        "confirmation_file": str(confirm_path) if confirm_path else None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"PASS  已将连接器配置到实例目录: {dest_manifest}")
            if args.verify_unit:
                print(f"PASS  已登记金额单位核实依据: {args.verify_unit}")
            if confirm_path:
                print(f"PASS  已保存本户口径确认档案: {confirm_path}")
        return 0

    return 0


def _parse_cli_date(raw: str | None) -> date | None:
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"非法日期 {raw!r}（须为 YYYY-MM-DD）") from exc


def _load_probe_facts(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {}
    try:
        payload: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        if os.path.isfile(raw):
            payload = json.loads(Path(raw).read_text(encoding="utf-8"))
        else:
            raise ValueError(f"--probe 既非合法 JSON 也非存在的文件路径: {raw!r}") from exc
    if not isinstance(payload, dict):
        raise ValueError("--probe 解析结果必须为 JSON 对象")
    return payload


def _run_v2_cmd(args: argparse.Namespace, folder: Path, parser: argparse.ArgumentParser) -> int:
    cmd = args.v2_command

    if cmd == "compile-config":
        from collections.abc import Mapping

        import yaml

        from shangmao.v2_config.compiler import (
            ConfigCandidate,
            compile_config,
            render_explanation_sheet,
            write_lock_file,
        )
        from shangmao.v2_config.registry import load_param_registry

        reg = load_param_registry()
        answers_path = Path(args.answers)
        raw = yaml.safe_load(answers_path.read_text(encoding="utf-8-sig"))
        answers = raw.get("answers") if isinstance(raw, Mapping) and "answers" in raw else raw
        if not isinstance(answers, Mapping):
            parser.exit(2, "答案 YAML 必须为映射（顶层 key->value 或 answers 键包裹）\n")
        raw_ev_refs = raw.get("available_evidence_refs") if isinstance(raw, Mapping) else None
        raw_owners = raw.get("allowed_signoff_owners") if isinstance(raw, Mapping) else None
        ev_refs: set[str] = {
            str(x).strip()
            for x in (*(raw_ev_refs or ()), *(args.evidence_ref or ()))
            if isinstance(x, str) and x.strip()
        }
        signoff_owners: set[str] = {
            str(x).strip()
            for x in (*(raw_owners or ()), *(args.signoff_owner or ()))
            if isinstance(x, str) and x.strip()
        }
        candidates: list[ConfigCandidate] = []
        for key, val in answers.items():
            if not isinstance(key, str):
                parser.exit(2, "答案键必须为字符串\n")
            spec = reg.get(key)
            if spec is None:
                parser.exit(2, f"参数 {key!r} 未在 param_registry_v2.yaml 登记\n")
            # 按注册表唯一归口层（writable_by）映射为 ConfigCandidate 的 source_layer，
            # 确保候选值通过 L1-L6 单一归口校验，杜绝外部候选越层伪造。
            value: Any = val
            signoff_owner = None
            evidence_ref = None
            if isinstance(val, Mapping) and "value" in val:
                value = val.get("value")
                signoff_owner = val.get("signoff_owner")
                evidence_ref = val.get("evidence_ref")
            candidates.append(
                ConfigCandidate(
                    key=key,
                    value=value,
                    layer=spec.writable_by,
                    source=str(key),
                    signoff_owner=signoff_owner if isinstance(signoff_owner, str) else None,
                    evidence_ref=evidence_ref if isinstance(evidence_ref, str) else None,
                )
            )
        try:
            probe_facts = _load_probe_facts(args.probe)
            compiled = compile_config(
                args.tenant,
                candidates,
                probe_facts=probe_facts or None,
                available_evidence_refs=frozenset(ev_refs) if ev_refs else None,
                allowed_signoff_owners=frozenset(signoff_owners) if signoff_owners else None,
                as_of_date=_parse_cli_date(args.as_of),
            )
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        out_dir = Path(args.out)
        lock_path = write_lock_file(compiled, out_dir)
        for role in ("boss", "finance", "ops", "scm", "sales"):
            sheet = render_explanation_sheet(compiled, role)
            (out_dir / f"生效参数解释单_{role}.md").write_text(sheet, encoding="utf-8")
        print(
            json.dumps(
                {
                    "config_hash": compiled.config_hash,
                    "capability_bits": compiled.capability_bits,
                    "lock_file": str(lock_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if cmd == "explain-config":
        from shangmao.v2_config.compiler import (
            CompiledConfig,
            load_v2_config_or_none,
            render_explanation_sheet,
        )
        from shangmao.v2_runtime import load_v2_runtime_context

        tenant_dir = Path(args.tenant_dir)
        allowed_root = Path(args.allowed_root) if args.allowed_root else tenant_dir.parent
        try:
            ctx = load_v2_runtime_context(tenant_dir, allowed_root=allowed_root)
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        if ctx is None:
            parser.exit(2, f"未找到有效锁文件 effective_config.lock.yaml: {tenant_dir}\n")
        lock_doc = load_v2_config_or_none(tenant_dir, allowed_root=allowed_root)
        if lock_doc is None:
            parser.exit(2, "锁文件 SHA-256 完整性校验失败，拒绝解释\n")
        compiled = CompiledConfig(
            tenant_id=str(lock_doc.get("tenant_id") or ""),
            effective_entries=dict(lock_doc.get("effective_entries") or {}),
            capability_bits=dict(lock_doc.get("capability_bits") or {}),
            config_hash=str(lock_doc.get("config_hash") or ""),
            safety_floor_enabled=tuple(lock_doc.get("safety_floor_enabled") or ()),
        )
        print(render_explanation_sheet(compiled, args.role), end="")
        return 0

    if cmd == "check-dirty":
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.reconcile.master_dirty_checks import scan_master_dirty_db

        if args.role not in ("boss", "finance", "ops", "scm", "admin"):
            parser.exit(2, f"岗位 {args.role!r} 无权查询主数据脏点体检\n")
        as_of = _parse_cli_date(args.as_of) or date.today()
        with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
            dirty_report = scan_master_dirty_db(session, args.tenant, as_of_date=as_of)
        findings = [
            {
                "check_id": f.check_id,
                "severity": f.severity.value,
                "entity_type": f.entity_type,
                "entity_key": f.entity_key,
                "detail": f.detail,
                "affected_amount_cents": f.affected_amount_cents,
                "remediation_action": f.remediation_action,
            }
            for f in dirty_report.findings
        ]
        todos = [
            {
                "check_id": f.check_id,
                "severity": f.severity.value,
                "entity_key": f.entity_key,
                "detail": f.detail,
                "affected_amount_cents": f.affected_amount_cents,
            }
            for f in dirty_report.todo_ranked
        ]
        if args.json:
            print(
                json.dumps(
                    {
                        "blocking_count": dirty_report.blocking_count,
                        "data_complete": dirty_report.data_complete,
                        "finding_count": len(dirty_report.findings),
                        "todo_ranked": todos,
                        "findings": findings,
                        "disclosures": dirty_report.disclosures,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"阻断项 {dirty_report.blocking_count} ｜ 异常 {len(dirty_report.findings)} ｜ "
                f"数据完整 {dirty_report.data_complete}"
            )
            for f in dirty_report.todo_ranked:
                print(f"  [{f.severity.value}] {f.check_id} {f.entity_key}: {f.detail}")
            for d in dirty_report.disclosures:
                print(f"  DISC {d}")
        return 0

    if cmd == "safety-floor":
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.reconcile.safety_floor import evaluate_safety_floor
        from shangmao.v2_runtime import sanitize_safety_floor_for_role

        if args.role not in ("boss", "finance", "ops", "scm", "admin"):
            parser.exit(2, f"岗位 {args.role!r} 无权查询公司资金安全带\n")
        as_of = _parse_cli_date(args.as_of) or date.today()
        with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
            raw_safety = evaluate_safety_floor(session, args.tenant, as_of_date=as_of)
            safety_report = sanitize_safety_floor_for_role(raw_safety, args.role)
        if args.json:
            print(
                json.dumps(
                    {
                        "alerts": [
                            {
                                "invariant_id": a.invariant_id,
                                "severity": a.severity,
                                "delivery_channel": a.delivery_channel,
                                "title": a.title,
                                "detail": a.detail,
                                "amount_cents": a.amount_cents,
                                "evidence_docs": list(a.evidence_docs),
                                "missing_data_disclosure": a.missing_data_disclosure,
                            }
                            for a in safety_report.alerts
                        ],
                        "disclosures": safety_report.disclosures,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"资金安全带告警 {len(safety_report.alerts)} 条")
            for a in safety_report.alerts:
                print(f"  [{a.invariant_id}|{a.severity}] {a.title}")
            for d in safety_report.disclosures:
                print(f"  DISC {d}")
        return 0

    if cmd == "today-actions":
        from shangmao.actions.loop import MAX_DAILY_PUSH_CAP, get_role_home_today_todos
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.v2_runtime import sanitize_sales_todo_text

        as_of = _parse_cli_date(args.as_of) or date.today()
        clamped_cap = min(max(int(args.cap), 1), MAX_DAILY_PUSH_CAP)
        with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
            todo_report = get_role_home_today_todos(
                session,
                args.tenant,
                role=args.role,
                user_id=args.user,
                as_of_date=as_of,
                daily_push_cap=clamped_cap,
            )
        if args.json:
            items_out: list[dict[str, Any]] = []
            for item in todo_report.items:
                safe_title = (
                    sanitize_sales_todo_text(item.title) if args.role == "sales" else item.title
                )
                entry: dict[str, Any] = {
                    "item_kind": item.item_kind,
                    "ref_id": item.ref_id,
                    "signal_code": item.signal_code,
                    "severity": item.severity,
                    "title": safe_title,
                    "due_date": item.due_date.isoformat() if item.due_date else None,
                    "is_overdue": item.is_overdue,
                    "card_id": item.card_id,
                    "verification_level": item.verification_level,
                    "evidence_docs": list(item.evidence_docs),
                }
                if args.role != "sales":
                    entry["amount_cents"] = item.amount_cents
                items_out.append(entry)
            print(
                json.dumps(
                    {
                        "items": items_out,
                        "disclosures": list(todo_report.disclosures),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"今日要办 {len(todo_report.items)} 条（上限 {todo_report.effective_push_cap}）")
            for item in todo_report.items:
                safe_title = (
                    sanitize_sales_todo_text(item.title) if args.role == "sales" else item.title
                )
                print(f"  [{item.severity}] {safe_title} ({item.item_kind}#{item.ref_id})")
            for d in todo_report.disclosures:
                print(f"  DISC {d}")
        return 0

    if cmd == "waterfall":
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.semantic.gross_margin_waterfall import (
            compute_gross_margin_waterfall_db,
            render_waterfall_summary,
        )

        if args.role not in ("boss", "finance", "admin"):
            parser.exit(2, f"岗位 {args.role!r} 无权查询毛利归因瀑布\n")
        with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
            waterfall_report = compute_gross_margin_waterfall_db(
                session,
                args.tenant,
                baseline_period=args.baseline,
                current_period=args.current,
                split_dimension=args.split,
            )
        if args.json:
            payload = waterfall_report.to_internal_payload()
            payload["summary_text"] = render_waterfall_summary(waterfall_report)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(render_waterfall_summary(waterfall_report))
        return 0

    if cmd == "eval":
        from shangmao.eval_v2.engine import (
            deterministic_reference_responder,
            generate_eval_suite,
            run_eval_suite,
        )

        suite = generate_eval_suite(seed=args.seed)
        eval_report = run_eval_suite(suite, deterministic_reference_responder)
        if args.json:
            print(
                json.dumps(
                    {
                        "total_cases": eval_report.total_cases,
                        "passed_cases": eval_report.passed_cases,
                        "failed_cases": eval_report.failed_cases,
                        "pass_rate": eval_report.pass_rate,
                        "abstention_total": eval_report.abstention_total,
                        "abstention_contract_passed": eval_report.abstention_contract_passed,
                        "grader_failure_counts": eval_report.grader_failure_counts,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"通过率 {eval_report.passed_cases}/{eval_report.total_cases} "
                f"（{eval_report.pass_rate * 100:.2f}%）"
            )
            print(
                f"拒答契约通过 {eval_report.abstention_contract_passed}/"
                f"{eval_report.abstention_total}"
            )
            for key, cnt in eval_report.grader_failure_counts.items():
                if cnt:
                    print(f"门禁失败 {key}: {cnt}")
        return 1 if eval_report.failed_cases > 0 else 0

    if cmd == "validate-cards":
        from shangmao.actions.cards import (
            DEFAULT_CARDS_PATH,
            CardValidationError,
            load_strategy_cards,
        )
        from shangmao.knowledge.v2_insight_cards import (
            InsightCardValidationError,
            load_insight_card_library,
        )

        as_of = _parse_cli_date(args.as_of) or date.today()
        repo_root = Path(__file__).resolve().parents[2]
        strategy_file = Path(args.strategy_file) if args.strategy_file else DEFAULT_CARDS_PATH
        insight_file = (
            Path(args.insight_file)
            if args.insight_file
            else repo_root / "configs_v2" / "insight_cards" / "sample_licensed_cards.yaml"
        )
        rc = 0
        try:
            lib = load_strategy_cards(strategy_file, as_of_date=as_of)
            print(f"PASS 策略卡 {len(lib.cards)} 张")
        except CardValidationError as exc:
            rc = 1
            print(f"FAIL 策略卡: {exc}")
        try:
            ilib = load_insight_card_library(insight_file, as_of_date=as_of)
            print(f"PASS 洞见卡 {len(ilib.cards)} 张")
        except InsightCardValidationError as exc:
            rc = 1
            print(f"FAIL 洞见卡: {exc}")
        return rc

    if cmd == "expiry-clearance":
        from dataclasses import asdict
        from decimal import Decimal as _Dec

        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
        from shangmao.v2_runtime import load_v2_runtime_context

        as_of = _parse_cli_date(args.as_of) or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        tenant_dir = (
            folder / args.tenant
            if (folder / args.tenant / "effective_config.lock.yaml").exists()
            or (folder / args.tenant / "effective_config.lock.yaml").is_symlink()
            else folder
        )
        runtime = load_v2_runtime_context(
            tenant_dir, allowed_root=folder, expected_tenant_id=args.tenant
        )
        with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
            exp_rep = evaluate_expiry_clearance(
                session,
                args.tenant,
                as_of_date=as_of,
                rule=(runtime.expiry_tier_rule if runtime is not None else None),
                discount_assumptions=(
                    runtime.clearance_discount_assumptions if runtime is not None else None
                ),
            )
        if args.json:
            def _enc(obj: Any) -> Any:
                if isinstance(obj, (_Dec, date)):
                    return str(obj)
                return obj

            print(json.dumps(asdict(exp_rep), ensure_ascii=False, indent=2, default=_enc))
        else:
            print(
                f"临期分级（截至 {exp_rep.as_of_date}，岗位 {exp_rep.viewer_role}）："
                f"可售临期 {len(exp_rep.sellable_near_expiry)} 批，"
                f"残次仓隔离 {len(exp_rep.damaged_isolated_batches)} 批"
            )
            for t_name, cnt in exp_rep.tier_counts.items():
                if cnt:
                    print(f"  - {t_name}: {cnt} 批")
        return 0

    if cmd == "whatif-sandbox":
        from dataclasses import asdict
        from decimal import Decimal as _Dec

        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.sandbox_whatif.engine import WhatIfLevers, run_historical_whatif_sandbox
        from shangmao.v2_runtime import load_v2_runtime_context

        tenant_dir = (
            folder / args.tenant
            if (folder / args.tenant / "effective_config.lock.yaml").exists()
            or (folder / args.tenant / "effective_config.lock.yaml").is_symlink()
            else folder
        )
        runtime = load_v2_runtime_context(
            tenant_dir, allowed_root=folder, expected_tenant_id=args.tenant
        )
        levers = WhatIfLevers(
            price_change_bps=args.price_bps,
            free_gift_ratio=_Dec(args.gift_ratio),
            extra_promo_fee_cents=args.promo_cents,
            commission_delta_bps=args.commission_bps,
        )
        with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
            wf_rep = run_historical_whatif_sandbox(
                session,
                args.tenant,
                period=args.period,
                levers=levers,
                brand_or_category=args.category,
                max_missing_cost_ratio=(
                    min(runtime.missing_cost_sales_ratio_max, _Dec("0.05"))
                    if runtime is not None
                    else _Dec("0.05")
                ),
            )
        if args.json:
            def _enc2(obj: Any) -> Any:
                if isinstance(obj, (_Dec, date)):
                    return str(obj)
                return obj

            print(json.dumps(asdict(wf_rep), ensure_ascii=False, indent=2, default=_enc2))
        else:
            print(wf_rep.summary_text)
            print(f"Verifier 2.0 校验：{'PASS' if wf_rep.verifier_ok else 'FAIL'}")
        return 0 if wf_rep.verifier_ok else 1

    if cmd == "shadow-report":
        from dataclasses import asdict

        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.eval_v2.blind_ab_and_shadow import evaluate_shadow_run_acceptance_db

        with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
            s_rep = evaluate_shadow_run_acceptance_db(
                session, args.tenant, period=args.period
            )
        if args.json:
            print(json.dumps(asdict(s_rep), ensure_ascii=False, indent=2))
        else:
            print(f"影子运行月度验收（{s_rep.period}）：{s_rep.overall_status}")
            for g in s_rep.gates:
                print(f"  [{g.status}] {g.title}: {g.observed}（门禁 {g.threshold}）")
        return 0 if s_rep.overall_status == "passed" else 1

    if cmd == "blind-ab":
        from dataclasses import asdict
        from decimal import Decimal as _Dec

        from shangmao.eval_v2.blind_ab_and_shadow import (
            BlindABRating,
            BlindABSourcePair,
            build_blind_ab_pack,
            evaluate_blind_ab,
        )

        pairs_raw = json.loads(Path(args.pairs_file).read_text(encoding="utf-8"))
        src_pairs = [
            BlindABSourcePair(
                pair_id=str(p["pair_id"]),
                prompt=str(p["prompt"]),
                context_summary=str(p.get("context_summary", "")),
                baseline_model_id=str(p.get("baseline_model_id", "baseline")),
                candidate_model_id=str(p.get("candidate_model_id", "candidate")),
                baseline_response=str(p["baseline_response"]),
                candidate_response=str(p["candidate_response"]),
                domain_tag=str(p.get("domain_tag", "general")),
            )
            for p in pairs_raw
        ]
        created_dt = _parse_cli_date(args.created_date) or datetime.now(
            ZoneInfo("Asia/Shanghai")
        ).date()
        pack = build_blind_ab_pack(
            args.pack_id, src_pairs, seed=args.seed, created_date=created_dt
        )
        if not args.ratings_file:
            out_obj = {
                "pack_id": pack.pack_id,
                "seed": pack.seed,
                "created_date": pack.created_date.isoformat(),
                "manifest_sha256": pack.manifest_sha256,
                "rater_items": [asdict(x) for x in pack.rater_items],
            }
            print(json.dumps(out_obj, ensure_ascii=False, indent=2))
            return 0
        expected_sha = str(args.expected_manifest_sha256 or "").strip()
        if not expected_sha:
            raise ValueError(
                "评分模式必须传入 --expected-manifest-sha256 锁定已分发盲选包指纹，"
                "禁止未核对原分发清单直接计分"
            )
        if pack.manifest_sha256 != expected_sha:
            raise ValueError(
                f"重建盲选包 manifest_sha256={pack.manifest_sha256} 与分发指纹 "
                f"{expected_sha} 不一致，疑似题面或候选答案被篡改，拒绝计分"
            )
        ratings_raw = json.loads(Path(args.ratings_file).read_text(encoding="utf-8"))
        ratings = [
            BlindABRating(
                pair_id=str(r["pair_id"]),
                rater_id=str(r["rater_id"]),
                choice=str(r["choice"]),
                error_reasons=tuple(str(x) for x in (r.get("error_reasons") or [])),
                note=str(r.get("note", "")),
            )
            for r in ratings_raw
        ]
        ab_rep = evaluate_blind_ab(pack, ratings)
        if args.json:
            def _enc3(obj: Any) -> Any:
                if isinstance(obj, (_Dec, date)):
                    return str(obj)
                return obj

            print(json.dumps(asdict(ab_rep), ensure_ascii=False, indent=2, default=_enc3))
        else:
            print(
                f"真人盲选 A/B（{ab_rep.pack_id}）：{ab_rep.gate_status} | "
                f"α={ab_rep.krippendorff_alpha} | "
                f"候选胜率={ab_rep.candidate_win_rate_all} | "
                f"都不能用={ab_rep.neither_usable_count}"
            )
        return 0 if ab_rep.gate_status == "passed" else 1

    if cmd == "diagnose-mechanism":
        import yaml as _yaml

        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import (
            diagnose_case_from_db,
            load_regression_cases,
            parse_identity_registry,
            render_report_for_role,
            run_single_regression_case,
        )

        if args.case_id:
            cases_file = Path(args.cases_file) if args.cases_file else None
            _sid, _auth, _note, reg_cases = load_regression_cases(cases_file)
            matched = [c for c in reg_cases if c.case_id == args.case_id]
            if not matched:
                parser.exit(2, f"未在回归样例中找到 case_id={args.case_id!r}\n")
            rep = run_single_regression_case(matched[0])
            payload = render_report_for_role(rep, args.role)
        else:
            if not (args.tenant and args.store and args.sku and args.start and args.end):
                parser.exit(
                    2,
                    "请传入 --case-id 跑回归样例，"
                    "或同时传入 --tenant/--store/--sku/--start/--end 查库\n",
                )
            w_start = _parse_cli_date(args.start)
            w_end = _parse_cli_date(args.end)
            assert w_start is not None and w_end is not None
            term_obs: dict[str, list[dict[str, Any]]] | None = None
            extra_reg = None
            if args.terminal_file:
                raw_tf = _yaml.safe_load(Path(args.terminal_file).read_text(encoding="utf-8"))
                if isinstance(raw_tf, dict):
                    term_obs = raw_tf.get("observations") or raw_tf
                    if isinstance(raw_tf.get("identity_registry"), dict):
                        extra_reg = parse_identity_registry(raw_tf["identity_registry"])
            with rls_session(
                args.tenant,
                args.user,
                args.role,
                engine=app_engine(),
                read_only=True,
            ) as session:
                rep = diagnose_case_from_db(
                    session,
                    args.tenant,
                    case_id=args.label or f"DB-{args.store}-{args.sku}",
                    store_canonical_key=args.store,
                    canonical_sku=args.sku,
                    channel=args.channel,
                    window_start=w_start,
                    window_end=w_end,
                    role=args.role,
                    pack_key=args.pack_key,
                    terminal_observations=term_obs,
                    extra_identity_registry=extra_reg,
                )
            payload = render_report_for_role(rep, args.role)

        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(payload["verified_summary_text"])
        return 0

    if cmd == "diagnose-benchmark":
        from shangmao.diagnosis import run_diagnosis_benchmark

        b_rep = run_diagnosis_benchmark(
            regression_path=Path(args.cases_file) if args.cases_file else None,
            mechanism_cases_path=(
                Path(args.mechanism_cases_file) if args.mechanism_cases_file else None
            ),
        )
        if args.json:
            print(json.dumps(b_rep.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(
                f"机制诊断同批样例对照（{b_rep.suite_id} | 口径={b_rep.data_authenticity} | "
                f"真实业务验收={b_rep.is_business_acceptance}）"
            )
            for agg in b_rep.aggregates:
                print(
                    f"  {agg.method_name:28s} "
                    f"故障点={agg.fault_stage_hits}/{agg.total_cases} "
                    f"证据回查={agg.evidence_traceable_hits}/{agg.total_cases} "
                    f"克制={agg.restraint_hits}/{agg.total_cases} "
                    f"动作改判={agg.action_decision_hits}/{agg.total_cases} "
                    f"四项全过={agg.all_four_pass_hits}/{agg.total_cases}"
                )
        mech_agg = next(a for a in b_rep.aggregates if a.method_name == "mechanism_diagnosis")
        return 0 if mech_agg.all_four_pass_hits == mech_agg.total_cases else 1

    if cmd == "growth-skills":
        from shangmao.diagnosis import list_registered_skills

        specs = list_registered_skills()
        if args.json:
            print(
                json.dumps(
                    {
                        "read_only": True,
                        "auto_writeback_allowed": False,
                        "count": len(specs),
                        "skills": [s.to_summary_dict() for s in specs],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"已注册 {len(specs)} 个可复用增长机制诊断技能（全只读、零自动写回）：")
            for s in specs:
                erp_tag = (
                    "ERP现成可用"
                    if "erp_ready" in s.status
                    else "需补终端POS/菜单快照"
                )
                chain_str = " → ".join(st.label for st in s.shortest_business_chain)
                print(f"  - {s.skill_id} (v{s.version}) [{erp_tag}]  {s.title}")
                print(f"      目标决策：{s.target_decision}")
                print(f"      业务链：{chain_str}")
        return 0

    if cmd == "diagnose-growth":
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import (
            diagnose_credit_stuffing_from_db,
            diagnose_hidden_churn_from_db,
            diagnose_people_supply_from_db,
            diagnose_whitespace_from_db,
            render_report_for_role,
        )

        skill_alias = {
            "whitespace": "sellable_not_sold_whitespace",
            "sellable_not_sold_whitespace": "sellable_not_sold_whitespace",
            "hidden-churn": "apparent_churn_hidden_blocker",
            "apparent_churn_hidden_blocker": "apparent_churn_hidden_blocker",
            "credit-stuffing": "credit_fueled_growth_or_stuffing",
            "credit_fueled_growth_or_stuffing": "credit_fueled_growth_or_stuffing",
            "people-supply": "sales_org_incentive_supply_diag",
            "sales_org_incentive_supply_diag": "sales_org_incentive_supply_diag",
        }[args.skill]

        try:
            with rls_session(
                args.tenant,
                args.user,
                args.role,
                engine=app_engine(),
                read_only=True,
            ) as session:
                if skill_alias == "sellable_not_sold_whitespace":
                    if not (args.sku and args.start and args.end):
                        parser.exit(
                            2,
                            "whitespace 技能必填 --sku、--start、--end\n",
                        )
                    w0 = _parse_cli_date(args.start)
                    w1 = _parse_cli_date(args.end)
                    assert w0 is not None and w1 is not None
                    rep = diagnose_whitespace_from_db(
                        session,
                        args.tenant,
                        case_id=args.label or f"WS-{args.store}-{args.sku}",
                        store_canonical_key=args.store,
                        canonical_sku=args.sku,
                        window_start=w0,
                        window_end=w1,
                        role=args.role,
                        credit_limit_cents=args.credit_limit_cents,
                        business_posture=args.posture,
                    )
                elif skill_alias == "apparent_churn_hidden_blocker":
                    aod = _parse_cli_date(args.as_of) if args.as_of else date.today()
                    assert aod is not None
                    rep = diagnose_hidden_churn_from_db(
                        session,
                        args.tenant,
                        case_id=args.label or f"CHURN-{args.store}",
                        store_canonical_key=args.store,
                        as_of_date=aod,
                        role=args.role,
                        lookback_days=int(args.lookback_days),
                        credit_limit_cents=args.credit_limit_cents,
                        business_posture=args.posture,
                    )
                elif skill_alias == "sales_org_incentive_supply_diag":
                    aod = _parse_cli_date(args.as_of) if args.as_of else date.today()
                    assert aod is not None
                    rep = diagnose_people_supply_from_db(
                        session,
                        args.tenant,
                        case_id=args.label or f"PEOPLE-{args.store}",
                        store_canonical_key=args.store,
                        as_of_date=aod,
                        role=args.role,
                        credit_limit_cents=args.credit_limit_cents,
                        business_posture=args.posture,
                    )
                else:
                    if not (
                        args.baseline_start
                        and args.baseline_end
                        and args.start
                        and args.end
                    ):
                        parser.exit(
                            2,
                            "credit-stuffing 技能必填 --baseline-start/--baseline-end/"
                            "--start/--end\n",
                        )
                    b0 = _parse_cli_date(args.baseline_start)
                    b1 = _parse_cli_date(args.baseline_end)
                    c0 = _parse_cli_date(args.start)
                    c1 = _parse_cli_date(args.end)
                    assert b0 and b1 and c0 and c1
                    rep = diagnose_credit_stuffing_from_db(
                        session,
                        args.tenant,
                        case_id=args.label or f"CS-{args.store}",
                        store_canonical_key=args.store,
                        baseline_start=b0,
                        baseline_end=b1,
                        current_start=c0,
                        current_end=c1,
                        role=args.role,
                        business_posture=args.posture,
                    )
        except (PermissionError, LookupError, ValueError) as exc:
            parser.exit(2, f"增长机制诊断失败：{exc}\n")

        payload = render_report_for_role(rep, args.role)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(payload["verified_summary_text"])
        return 0

    if cmd == "meta-diagnose":
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import run_meta_thinking_diagnosis_from_db

        aod = _parse_cli_date(args.as_of) if args.as_of else date.today()
        assert aod is not None
        try:
            with rls_session(
                args.tenant,
                args.user,
                args.role,
                engine=app_engine(),
                read_only=True,
            ) as session:
                meta_res = run_meta_thinking_diagnosis_from_db(
                    session,
                    args.tenant,
                    query=args.query,
                    store_canonical_key=args.store,
                    as_of_date=aod,
                    role=args.role,
                    case_id=args.label or f"META-{args.store}",
                    canonical_sku=args.sku,
                    window_start=_parse_cli_date(args.start) if args.start else None,
                    window_end=_parse_cli_date(args.end) if args.end else None,
                    baseline_start=(
                        _parse_cli_date(args.baseline_start) if args.baseline_start else None
                    ),
                    baseline_end=_parse_cli_date(args.baseline_end) if args.baseline_end else None,
                    lookback_days=int(args.lookback_days),
                    credit_limit_cents=args.credit_limit_cents,
                    business_posture=args.posture,
                )
        except (PermissionError, LookupError, ValueError) as exc:
            parser.exit(2, f"四层增长元思考诊断失败：{exc}\n")

        out = meta_res.to_dict()
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            rp = out["routing_plan"]
            print(
                f"四层元思考诊断（定性={rp['problem_type_label']} / "
                f"对象={rp['analysis_object_label']} "
                f"/ 选用技能={','.join(rp['selected_skill_ids'])}）"
            )
            print(f"排噪结论：{out['noise_filter']['adjusted_baseline_note']}")
            for r in out["executed_reports"]:
                print(r["verified_summary_text"])
        return 0

    if cmd == "flywheel-demo":
        from shangmao.diagnosis import run_flywheel_demo

        demo_out = run_flywheel_demo()
        if args.json:
            print(json.dumps(demo_out, ensure_ascii=False, indent=2))
        else:
            bt = demo_out["time_split_backtest"]
            pk = demo_out["candidate_learning_pack"]
            gt = demo_out["promotion_gate"]
            print(
                f"增长诊断自优化飞轮演示（口径={demo_out['data_authenticity']} | "
                f"真实业务验收={demo_out['is_business_acceptance']}）"
            )
            print(
                f"  候选学习包：{pk['pack_id']}"
                f"（状态={pk['status']}，自动生效={pk['auto_applied']}）"
            )
            print(
                f"  时间切分回测：{bt['gate_status']}（样本={bt['sample_count']}，"
                f"基线命中率={bt['baseline_metrics']['fault_precision']} → "
                f"候选命中率={bt['candidate_metrics']['fault_precision']}）"
            )
            print(
                f"  四道门禁结果：{gt['promotion_status']}（当前生效版本={gt['active_version']}，"
                f"回滚锚点={gt['rollback_to_version']}）"
            )
            for reason in gt["reasons"]:
                print(f"    - {reason}")
        return 0

    if cmd == "flywheel-run":
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import run_flywheel_learning_cycle_db

        aod = _parse_cli_date(args.as_of) if args.as_of else date.today()
        assert aod is not None
        try:
            with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
                out = run_flywheel_learning_cycle_db(
                    session,
                    args.tenant,
                    as_of_date=aod,
                    role=args.role,
                    triggered_by="manual",
                    min_feedback_samples=args.min_samples,
                    min_erp_stores=args.min_stores,
                )
        except (PermissionError, ValueError, LookupError) as exc:
            parser.exit(2, f"飞轮持续回测运行失败：{exc}\n")
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            bf = out["backfill"]
            print(
                f"持续自学习飞轮已完成（截至 {out['as_of_date']} | "
                f"自动改生产={out['auto_applied']}）"
            )
            print(
                f"  实绩回填：更新 {bf['updated_count']} 条"
                f"（改善 {bf['improved_count']} / 无变化 {bf['no_change_count']} / "
                f"误报 {bf['false_positive_count']}）"
            )
            print(
                f"  回测赛马：{out['backtest_runs_count']} 场 | "
                f"新生成待老板签认提案：{out['new_proposals_count']} 项"
            )
        return 0

    if cmd == "evolution-card":
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import build_boss_evolution_card_db

        try:
            with rls_session(
                args.tenant, args.user, args.role, engine=app_engine(), read_only=True
            ) as session:
                card = build_boss_evolution_card_db(session, args.tenant, role=args.role)
        except (PermissionError, ValueError, LookupError) as exc:
            parser.exit(2, f"获取老板进化签认卡失败：{exc}\n")
        if args.json:
            print(json.dumps(card, ensure_ascii=False, indent=2))
        else:
            print(card["headline"])
            for p in card["pending_proposals"]:
                print(f"  - [{p['proposal_id']}] ({p['status']}) {p['title']}")
                print(f"    {p['plain_summary']}")
        return 0

    if cmd == "proposal-approve":
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import approve_learning_proposal_db

        try:
            with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
                res = approve_learning_proposal_db(
                    session,
                    args.tenant,
                    args.proposal,
                    approved_by=args.approved_by or args.user,
                    role=args.role,
                    decision_note=args.note or "",
                )
        except (PermissionError, ValueError, LookupError) as exc:
            parser.exit(2, f"签认提案失败：{exc}\n")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(
                f"已签认晋级：{res['proposal_id']} -> 生效版本 {res['active_version']}"
                f"（一键回滚锚点：{res['rollback_to_version']}）"
            )
        return 0

    if cmd == "policy-rollback":
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import rollback_skill_policy_db

        try:
            with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
                res = rollback_skill_policy_db(
                    session,
                    args.tenant,
                    args.skill,
                    actor_id=args.user,
                    role=args.role,
                    reason=args.reason or "",
                )
        except (PermissionError, ValueError, LookupError) as exc:
            parser.exit(2, f"策略回滚失败：{exc}\n")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(
                f"已一键回滚：{res['skill_id']} {res['rolled_back_from']} -> "
                f"{res['restored_version']}"
            )
        return 0

    if cmd == "kb-sync-pack":
        from shangmao.config import config_directory
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import export_desensitized_kb_sync_pack_db

        try:
            with rls_session(
                args.tenant, args.user, args.role, engine=app_engine(), read_only=True
            ) as session:
                kb_pack = export_desensitized_kb_sync_pack_db(
                    session,
                    args.tenant,
                    role=args.role,
                    mark_exported=False,
                    config_dir=config_directory(),
                )
        except (PermissionError, ValueError, LookupError) as exc:
            parser.exit(2, f"导出脱敏知识库回流包失败：{exc}\n")
        print(json.dumps(kb_pack, ensure_ascii=False, indent=2))
        return 0

    if cmd == "kb-feedback-pack":
        from shangmao.config import config_directory
        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import (
            export_v3_feedback_pack_db,
            preview_v3_feedback_pack_db,
            resolve_instance_secret,
        )

        cfg_dir = Path(args.config_dir) if getattr(args, "config_dir", None) else config_directory()
        try:
            if args.export:
                if not args.preview_sha256:
                    parser.exit(2, "正式导出必须传入 --preview-sha256 预览哈希确认\n")
                with rls_session(
                    args.tenant, args.user, args.role, engine=app_engine()
                ) as session:
                    out = export_v3_feedback_pack_db(
                        session,
                        args.tenant,
                        role=args.role,
                        actor_id=args.user,
                        config_dir=cfg_dir,
                        instance_secret=resolve_instance_secret(),
                        preview_sha256=args.preview_sha256,
                    )
            else:
                with rls_session(
                    args.tenant, args.user, args.role, engine=app_engine(), read_only=True
                ) as session:
                    out = preview_v3_feedback_pack_db(
                        session,
                        args.tenant,
                        role=args.role,
                        config_dir=cfg_dir,
                        instance_secret=resolve_instance_secret(),
                    )
        except (PermissionError, ValueError, LookupError) as exc:
            parser.exit(2, f"v3 脱敏知识库回流导出失败：{exc}\n")
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if cmd == "candidate-proposals":
        from shangmao.diagnosis import (
            build_candidate_learning_pack_from_proposals,
            load_candidate_algorithm_proposals,
        )

        prop_reg = load_candidate_algorithm_proposals()
        prop_pack = build_candidate_learning_pack_from_proposals(prop_reg)
        prop_out = {
            "read_only": True,
            "auto_applied": False,
            "production_defaults_modified": False,
            "registry": prop_reg.to_dict(),
            "candidate_learning_pack": prop_pack.to_dict(),
        }
        if args.json:
            print(json.dumps(prop_out, ensure_ascii=False, indent=2))
        else:
            print(
                f"多店实证候选算法提案（包={prop_reg.pack_id} | 状态={prop_reg.status} | "
                f"自动生效={prop_reg.auto_applied} | 卫生检查={prop_reg.hygiene_ok}）"
            )
            for prop_item in prop_reg.proposals:
                print(
                    f"  - [{prop_item.proposal_id}] {prop_item.title} "
                    f"(现行={prop_item.current_production_default} -> "
                    f"候选={prop_item.proposed_default} / "
                    f"灰度={prop_item.shadow_toggle})"
                )
            print(
                f"  已淘汰/暂缓防呆项：{len(prop_reg.rejected_or_deferred_guardrails)} 条"
            )
        return 0

    if cmd == "rolling-backtest":
        from decimal import Decimal, InvalidOperation

        from shangmao.db.engine import app_engine
        from shangmao.db.session import rls_session
        from shangmao.diagnosis import (
            build_backtest_report_from_erp_rolling,
            build_candidate_learning_pack_from_proposals,
            evaluate_promotion_gate,
            load_candidate_algorithm_proposals,
        )
        from shangmao.eval_v2.rolling_backtest import run_erp_rolling_backtest_db

        try:
            h_start = date.fromisoformat(args.start) if args.start else None
            h_end = date.fromisoformat(args.end) if args.end else None
            cost_ratio = Decimal(str(args.max_missing_cost_ratio))
            if not cost_ratio.is_finite() or cost_ratio < Decimal("0") or cost_ratio > Decimal("1"):
                raise ValueError("max_missing_cost_ratio 必须在 [0, 1] 之间")
            with rls_session(
                args.tenant, args.user, args.role, engine=app_engine(), read_only=True
            ) as session:
                rb_report = run_erp_rolling_backtest_db(
                    session,
                    args.tenant,
                    history_start=h_start,
                    history_end=h_end,
                    train_window_days=args.train_days,
                    horizon_days=args.horizon_days,
                    embargo_days=args.embargo_days,
                    top_k=args.top_k,
                    min_folds=args.min_folds,
                    min_samples=args.min_samples,
                    metric_scope=args.scope,
                    max_missing_cost_ratio=cost_ratio,
                    require_return_coverage=bool(args.require_returns),
                )
        except (PermissionError, ValueError, LookupError, InvalidOperation) as exc:
            parser.exit(2, f"ERP 历史滚动回测失败：{exc}\n")

        rb_reg = load_candidate_algorithm_proposals()
        rb_pack = build_candidate_learning_pack_from_proposals(rb_reg)
        bt_bridge = build_backtest_report_from_erp_rolling(
            rb_report,
            candidate_strategy_id=args.candidate_strategy,
            min_samples=args.min_samples,
        )
        gate_preview = evaluate_promotion_gate(
            rb_pack, backtest_report=bt_bridge, regression_passed=True
        )
        rb_out = rb_report.to_dict()
        rb_out["flywheel_backtest_bridge"] = bt_bridge.to_dict()
        rb_out["promotion_gate_preview"] = gate_preview.to_dict()
        if args.json:
            print(json.dumps(rb_out, ensure_ascii=False, indent=2))
        else:
            print(rb_report.render_summary_text())
            for strat in rb_report.strategies:
                print(
                    f"  - {strat.strategy_id}: WMAPE={strat.wmape} | "
                    f"TopK命中={strat.topk_hit_rate} | "
                    f"跨店胜出={strat.store_win_ratio} | "
                    f"估算毛利(分)={strat.estimated_gross_profit_cents}"
                )
            print(f"  四门禁预检：{gate_preview.promotion_status}")
        return 0

    parser.exit(2, f"未知 v2 子命令: {cmd}\n")
    return 2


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
        update_user_account,
    )
    from shangmao.db.session import owner_session

    cmd = args.users_command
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


def _run_fetch_cmd(
    args: argparse.Namespace, folder: Path, parser: argparse.ArgumentParser
) -> int:
    """统一 10 大 ERP 自动抓取命令族（smb fetch list / login / run / import-bundle）。"""
    import getpass

    from shangmao.connectors.auto_fetch import (
        AutoFetchCredentials,
        _read_session_status,
        import_existing_bundle,
        list_fetchers_status,
        login_fetcher,
        parse_token_stdin_payload,
        resolve_fetcher_spec,
        run_auto_fetch,
        validate_tenant_id,
    )
    from shangmao.db.session import owner_session
    from shangmao.demo import DEMO_TENANT

    action = args.fetch_action or "list"
    maturity_labels = {
        "verified_ready": "一键就绪",
        "session_capture": "首次抓会话",
        "experimental": "实验性",
    }

    if action == "list":
        items = list_fetchers_status(folder)
        if args.json:
            print(json.dumps({"fetchers": items}, ensure_ascii=False, indent=2))
        else:
            print(f"已内置 {len(items)} 个 ERP 只读抓取器（支持中文别名直接调用）：")
            for item in items:
                sess = item["session"]
                if sess["has_session"] and sess["valid"]:
                    rem = sess.get("remaining_days")
                    sess_txt = (
                        f"已登录（剩余约 {rem} 天）" if rem is not None else "已缓存有效会话"
                    )
                elif sess["has_session"]:
                    sess_txt = "会话已过期（需重登）"
                else:
                    sess_txt = "未登录"
                ready = maturity_labels.get(str(item.get("maturity")), "就绪")
                if not item["script_ready"]:
                    ready = "缺脚本"
                print(
                    f"  - {item['system_id']:<18} {item['display_name']:<24}"
                    f" [{ready} | {sess_txt}]  必填: {', '.join(item['required_fields'])}"
                )
        return 0

    def _collect_creds(
        spec_id: str, *, prompt_missing: bool, manual: bool = False
    ) -> AutoFetchCredentials:
        creds = AutoFetchCredentials.from_env()
        use_creds_stdin = bool(getattr(args, "creds_stdin", False))
        use_token_stdin = bool(getattr(args, "token_stdin", False))
        if use_creds_stdin and use_token_stdin:
            parser.exit(2, "--creds-stdin 与 --token-stdin 不可同时使用\n")
        if use_token_stdin and manual:
            parser.exit(2, "--token-stdin 与 --manual 不可同时使用\n")
        if use_token_stdin and spec_id != "zhoupu":
            parser.exit(2, "--token-stdin 当前仅支持舟谱（zhoupu）JWT 令牌导入\n")
        if use_token_stdin:
            if sys.stdin.isatty():
                parser.exit(
                    2,
                    "--token-stdin 需要通过管道传入令牌，例如："
                    "pbpaste | uv run smb fetch login zhoupu --token-stdin\n",
                )
            raw_token = sys.stdin.read().strip()
            if not raw_token:
                parser.exit(2, "--token-stdin 标准输入为空，未收到令牌\n")
            try:
                parsed_tok = parse_token_stdin_payload(raw_token)
            except (json.JSONDecodeError, ValueError) as exc:
                parser.exit(2, f"--token-stdin 令牌解析失败: {exc}\n")
            if not parsed_tok.get("token"):
                parser.exit(2, "--token-stdin 未解析到有效的 authorization JWT\n")
            creds.token = parsed_tok["token"]
            if parsed_tok.get("cid"):
                creds.cid = parsed_tok["cid"]
            if parsed_tok.get("uid"):
                creds.uid = parsed_tok["uid"]
            if parsed_tok.get("host"):
                creds.host = parsed_tok["host"]
        if use_creds_stdin:
            raw_stdin = sys.stdin.read().strip()
            if raw_stdin:
                try:
                    parsed = json.loads(raw_stdin)
                except json.JSONDecodeError as exc:
                    parser.exit(2, f"--creds-stdin JSON 解析失败: {exc}\n")
                if not isinstance(parsed, dict):
                    parser.exit(2, "--creds-stdin 必须传入 JSON 对象\n")
                from_stdin = AutoFetchCredentials.from_dict(parsed)
                if from_stdin.account:
                    creds.account = from_stdin.account
                if from_stdin.password:
                    creds.password = from_stdin.password
                if from_stdin.host:
                    creds.host = from_stdin.host
                if from_stdin.erp_tenant:
                    creds.erp_tenant = from_stdin.erp_tenant
                if from_stdin.token:
                    creds.token = from_stdin.token
                if from_stdin.cid:
                    creds.cid = from_stdin.cid
                if from_stdin.uid:
                    creds.uid = from_stdin.uid
                if from_stdin.package_path:
                    creds.package_path = from_stdin.package_path
        if getattr(args, "account", None):
            creds.account = str(args.account).strip()
        if getattr(args, "host", None):
            creds.host = str(args.host).strip()
        if getattr(args, "erp_tenant", None):
            creds.erp_tenant = str(args.erp_tenant).strip()
        if getattr(args, "cid", None):
            creds.cid = str(args.cid).strip()
        if getattr(args, "uid", None):
            creds.uid = str(args.uid).strip()
        if getattr(args, "package_path", None):
            creds.package_path = str(args.package_path).strip()

        if (
            prompt_missing
            and not manual
            and not use_token_stdin
            and sys.stdin.isatty()
            and spec_id != "guanjiapo-a8"
        ):
            spec = resolve_fetcher_spec(spec_id)
            if "erp_tenant" in spec.required_fields and not creds.erp_tenant:
                creds.erp_tenant = input(f"请输入 {spec.display_name} 企业账号: ").strip()
            if "host" in spec.required_fields and not creds.host:
                creds.host = input(f"请输入 {spec.display_name} 系统地址: ").strip()
            if "account" in spec.required_fields and not creds.account and not creds.token:
                creds.account = input(f"请输入 {spec.display_name} 登录账号/手机号: ").strip()
            if "password" in spec.required_fields and not creds.password and not creds.token:
                creds.password = getpass.getpass(
                    f"请输入 {spec.display_name} 登录密码（输入时不回显）: "
                )
        return creds

    if action == "login":
        try:
            spec = resolve_fetcher_spec(args.system)
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        manual_mode = bool(getattr(args, "manual", False))
        creds = _collect_creds(spec.system_id, prompt_missing=True, manual=manual_mode)
        headed = not bool(getattr(args, "headless", False))
        try:
            res = login_fetcher(
                spec.system_id,
                home_dir=folder,
                creds=creds,
                headed=headed,
                manual=manual_mode,
                timeout_sec=int(getattr(args, "timeout", 240)),
            )
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            tag = "PASS" if res.get("ok") else "FAIL"
            print(f"{tag}  {res.get('message', '')}")
        return 0 if res.get("ok") else 2

    if action == "import-bundle":
        if args.tenant == DEMO_TENANT:
            parser.exit(2, "演示租户保留给合成种子，请指定企业租户\n")
        try:
            validate_tenant_id(args.tenant)
            spec = resolve_fetcher_spec(args.system)
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        allow_blocked = bool(getattr(args, "allow_blocked", False))
        try:
            if args.dry_run:
                result = import_existing_bundle(
                    args.bundle_dir,
                    system=spec.system_id,
                    tenant_id=args.tenant,
                    session=None,
                    dry_run=True,
                    allow_blocked=allow_blocked,
                )
            else:
                with owner_session() as session:
                    result = import_existing_bundle(
                        args.bundle_dir,
                        system=spec.system_id,
                        tenant_id=args.tenant,
                        session=session,
                        dry_run=False,
                        allow_blocked=allow_blocked,
                    )
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        if args.json:
            print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        else:
            tag = "PASS" if result.ok else "FAIL"
            print(f"{tag}  {result.message}")
            for d in result.disclosures:
                print(f"INFO  {d}")
            for w in result.warnings:
                print(f"WARN  {w}")
        return 0 if result.ok else 2

    if action == "run":
        if args.tenant == DEMO_TENANT:
            parser.exit(2, "演示租户保留给合成种子，请指定企业租户\n")
        try:
            validate_tenant_id(args.tenant)
            spec = resolve_fetcher_spec(args.system)
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")

        manual_mode = bool(getattr(args, "manual", False))
        token_stdin_mode = bool(getattr(args, "token_stdin", False))
        force_login = bool(args.force_login)
        can_reuse_session = (
            spec.auth_kind in ("jwt_browser", "session_capture")
            and not force_login
            and not manual_mode
            and not token_stdin_mode
            and _read_session_status(folder, spec)["valid"]
        )
        creds = _collect_creds(
            spec.system_id,
            prompt_missing=not can_reuse_session,
            manual=manual_mode,
        )

        need_import = (not bool(args.dry_run)) and (not bool(args.no_import))
        headed = not bool(getattr(args, "headless", False))

        # 数据库短事务延迟至抓取完成后的 Step 3 才打开，避免登录/验证码期间长事务占用 PG 连接
        result = run_auto_fetch(
            spec.system_id,
            tenant_id=args.tenant,
            home_dir=folder,
            creds=creds,
            session=None,
            session_factory=owner_session if need_import else None,
            days=int(args.days),
            start_date=args.start_date,
            end_date=args.end_date,
            out_dir=args.out_dir,
            dry_run=bool(args.dry_run),
            import_to_db=need_import,
            headed=headed,
            manual=manual_mode,
            force_login=force_login,
            allow_blocked=bool(getattr(args, "allow_blocked", False)),
        )

        if args.json:
            print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        else:
            tag = "PASS" if result.ok else "FAIL"
            print(f"{tag}  {result.message}")
            if result.date_range[0] and result.date_range[1]:
                print(f"      覆盖日期: {result.date_range[0]} ~ {result.date_range[1]}")
            for d in result.disclosures:
                print(f"INFO  {d}")
            for w in result.warnings:
                print(f"WARN  {w}")
        return 0 if result.ok else 2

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
        print(f"      直达链接（{payload['ttl_seconds']} 秒内有效，用完即作废）：{enter_url}")
        if not getattr(args, "no_open", False):
            print(f"      已请求系统原生浏览器打开：opened={browser_opened}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="smb")
    parser.add_argument("--config-dir", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in (
        "init",
        "setup-security",
        "db",
        "doctor",
        "seed-demo",
        "serve",
        "mapping",
        "import",
        "connectors",
        "fetch",
        "ontology",
        "v2",
        "users",
        "open-cockpit",
        "update",
        "mcp-serve",
        "geo",
    ):
        command = sub.add_parser(name)
        command.add_argument("--config-dir", type=Path, default=argparse.SUPPRESS)
        if name == "setup-security":
            command.add_argument("--pg-host", default=None, help="数据库主机（默认 127.0.0.1）")
            command.add_argument(
                "--pg-port", type=int, default=None, help="数据库端口（默认 5433）"
            )
            command.add_argument("--db-name", default=None, help="数据库名（默认 shangmao）")
            command.add_argument(
                "--compose-project",
                default=None,
                help="Docker Compose 项目名（默认沿用已有或 shangmao-bot）",
            )
            command.add_argument(
                "--rotate",
                action="store_true",
                help="强制轮换已有强口令与签名密钥（默认幂等保留已有强凭据）",
            )
            command.add_argument(
                "--skip-db-alter",
                action="store_true",
                help="仅生成/更新 0600 实例 runtime.env，不连接数据库执行 ALTER ROLE",
            )
            command.add_argument("--json", action="store_true")
        if name == "init":
            command.add_argument(
                "--migrate",
                action="store_true",
                help="初始化配置目录后自动执行数据库迁移至最新版本（等价于 smb db upgrade）",
            )
        if name == "db":
            db_sub = command.add_subparsers(dest="db_command", required=True)
            p_ds = db_sub.add_parser("start")
            p_ds.add_argument(
                "--pg-port",
                type=int,
                default=None,
                help="数据库端口（默认读取 runtime.env 或 5433）",
            )
            p_ds.add_argument("--db-name", default=None, help="数据库名（默认 shangmao）")
            p_ds.add_argument("--json", action="store_true")
            p_dst = db_sub.add_parser("stop")
            p_dst.add_argument("--json", action="store_true")
            p_dss = db_sub.add_parser("status")
            p_dss.add_argument("--pg-port", type=int, default=None)
            p_dss.add_argument("--json", action="store_true")
            p_du = db_sub.add_parser("upgrade")
            p_du.add_argument("--revision", default="head")
            p_dc = db_sub.add_parser("current")
            p_dc.add_argument("--json", action="store_true")
        if name == "mapping":
            command.add_argument("action", choices=["check"])
            command.add_argument("path", type=Path)
            command.add_argument(
                "--dir",
                type=Path,
                dest="source_dir",
                default=None,
                help="可选：核对数据文件是否存在",
            )
        if name == "import":
            command.add_argument("directory", type=Path)
            command.add_argument("--tenant", required=True)
            sources = command.add_mutually_exclusive_group()
            sources.add_argument("--mapping", type=Path)
            sources.add_argument("--connector")
            command.add_argument("--table", action="append", default=[])
            command.add_argument("--source-system", default="default")
            command.add_argument("--quarantine-unresolved", action="store_true")
            command.add_argument("--dry-run", action="store_true")
        if name == "connectors":
            conn_sub = command.add_subparsers(dest="connectors_action", required=False)
            p_clist = conn_sub.add_parser("list")
            p_clist.add_argument("--json", action="store_true")

            p_cval = conn_sub.add_parser("validate")
            p_cval.add_argument("target", nargs="?", help="连接器名称或 manifest.yaml 路径")
            p_cval.add_argument("--all", action="store_true")
            p_cval.add_argument("--json", action="store_true")

            p_crun = conn_sub.add_parser("run")
            p_crun.add_argument("target", help="连接器名称或 manifest.yaml 路径")
            p_crun.add_argument("--tenant", required=True)
            p_crun.add_argument("--dir", type=Path, dest="source_dir", default=None)
            p_crun.add_argument("--dry-run", action="store_true")
            p_crun.add_argument("--quarantine-unresolved", action="store_true")
            p_crun.add_argument("--table", action="append", default=[])
            p_crun.add_argument("--source-system", default=None)
            p_crun.add_argument("--include-unconfirmed-sku", action="store_true")
            p_crun.add_argument("--report-out", type=Path, default=None)
            p_crun.add_argument("--signoff-out", type=Path, default=None)
            p_crun.add_argument("--json", action="store_true")

            p_cinv = conn_sub.add_parser("inventory")
            p_cinv.add_argument(
                "target",
                help="连接器名称（如 zhoupu-erp / qince-sfa / lakala-yunzhanggui）",
            )
            p_cinv.add_argument("--dir", type=Path, dest="source_dir", required=True)
            p_cinv.add_argument("--tenant", default=None)
            p_cinv.add_argument("--json", action="store_true")

            p_clogin = conn_sub.add_parser("login")
            p_clogin.add_argument("target", help="连接器名称或 manifest.yaml 路径")
            p_clogin.add_argument("--account", default="demo-owner")
            p_clogin.add_argument("--ttl", type=int, default=3600)
            p_clogin.add_argument("--simulate-captcha", action="store_true")
            p_clogin.add_argument("--json", action="store_true")

            p_ccfg = conn_sub.add_parser("configure")
            p_ccfg.add_argument(
                "target",
                help="内置连接器名称（如 zhoupu-erp / qince-sfa / lakala-yunzhanggui）",
            )
            p_ccfg.add_argument("--verify-unit", default="", help="经办人确认后的金额单位核实依据")
            p_ccfg.add_argument("--account", default=None, help="已核实账套名称")
            p_ccfg.add_argument("--period-rule", default=None, help="统计业务日/确认日口径说明")
            p_ccfg.add_argument("--status-rule", default=None, help="单据生效状态口径说明")
            p_ccfg.add_argument("--control-total", default=None, help="财务对照控制数来源说明")
            p_ccfg.add_argument("--overwrite", action="store_true")
            p_ccfg.add_argument("--json", action="store_true")
        if name == "fetch":
            fetch_sub = command.add_subparsers(dest="fetch_action", required=False)

            p_flist = fetch_sub.add_parser("list")
            p_flist.add_argument("--json", action="store_true")

            p_flogin = fetch_sub.add_parser("login")
            p_flogin.add_argument(
                "system", help="ERP 系统代号或中文名（如 zhoupu / 舟谱 / lakala）"
            )
            p_flogin.add_argument(
                "--account", default=None, help="登录账号/手机号（密码经 SMB_ERP_PASSWORD 传入）"
            )
            p_flogin.add_argument("--host", default=None, help="可选：自定义系统地址")
            p_flogin.add_argument("--erp-tenant", default=None, help="可选：企业账号（勤策等需要）")
            p_flogin.add_argument("--cid", default=None, help="可选：手动指定舟谱企业 CID")
            p_flogin.add_argument("--uid", default=None, help="可选：手动指定舟谱用户 UID")
            p_flogin.add_argument(
                "--headless", action="store_true", help="优先无头模式（遇滑块自动切可见窗）"
            )
            p_flogin.add_argument(
                "--manual",
                action="store_true",
                help=(
                    "零对话密码与零 F12 模式：优先拉起独立非无痕原生 Edge/Chrome 窗口"
                    "（本机回环 CDP 自动取牌，绝不扫日常 Cookie；失败回退 WebView）由经办人亲自登录"
                ),
            )
            p_flogin.add_argument(
                "--creds-stdin",
                action="store_true",
                help="从标准输入读取 JSON 凭据（避免密码进入 shell history 或命令行参数）",
            )
            p_flogin.add_argument(
                "--token-stdin",
                action="store_true",
                help=(
                    "从标准输入导入在常用浏览器登录舟谱后复制的 14 天 authorization JWT"
                    "（支持原始 JWT / Bearer / Cookie 串 / JSON）"
                ),
            )
            p_flogin.add_argument("--timeout", type=int, default=240, help="登录等待超时秒数")
            p_flogin.add_argument("--json", action="store_true")

            p_frun = fetch_sub.add_parser("run")
            p_frun.add_argument(
                "system", help="ERP 系统代号或中文名（如 zhoupu / 舟谱 / lakala / 中科）"
            )
            p_frun.add_argument("--tenant", default="default", help="本机租户代号（默认 default）")
            p_frun.add_argument("--days", type=int, default=90, help="拉取最近多少天（默认 90 天）")
            p_frun.add_argument("--start-date", default=None, help="起始日期 YYYY-MM-DD")
            p_frun.add_argument("--end-date", default=None, help="结束日期 YYYY-MM-DD")
            p_frun.add_argument(
                "--account",
                default=None,
                help="登录账号/手机号（密码推荐交互输入或 --creds-stdin）",
            )
            p_frun.add_argument("--host", default=None, help="可选：自定义系统地址")
            p_frun.add_argument("--erp-tenant", default=None, help="可选：企业账号（勤策需要）")
            p_frun.add_argument("--cid", default=None, help="可选：舟谱企业 CID")
            p_frun.add_argument("--uid", default=None, help="可选：舟谱用户 UID")
            p_frun.add_argument("--package-path", default=None, help="管家婆 A8 本地数据包路径")
            p_frun.add_argument("--out-dir", type=Path, default=None, help="自定义三表输出目录")
            p_frun.add_argument(
                "--dry-run", action="store_true", help="仅验证连接与接口，不落盘不写库"
            )
            p_frun.add_argument(
                "--no-import", action="store_true", help="仅抓取三表落盘，暂不写入数据库"
            )
            p_frun.add_argument("--force-login", action="store_true", help="强制重新登录换取新令牌")
            p_frun.add_argument(
                "--headless", action="store_true", help="优先无头登录（遇滑块自动切可见窗）"
            )
            p_frun.add_argument(
                "--manual",
                action="store_true",
                help=(
                    "零对话密码与零 F12 模式：优先拉起独立非无痕原生 Edge/Chrome 窗口"
                    "（本机回环 CDP 自动取牌，绝不扫日常 Cookie；失败回退 WebView）由经办人亲自登录"
                ),
            )
            p_frun.add_argument(
                "--creds-stdin",
                action="store_true",
                help="从标准输入读取 JSON 凭据（避免密码进 shell history / argv）",
            )
            p_frun.add_argument(
                "--token-stdin",
                action="store_true",
                help=(
                    "从标准输入导入在常用浏览器登录舟谱后复制的 14 天 authorization JWT"
                    "（支持原始 JWT / Bearer / Cookie 串 / JSON）"
                ),
            )
            p_frun.add_argument(
                "--allow-blocked",
                action="store_true",
                help="显式放行 contract_status=blocked 的抓取产物（仅用于排障核对）",
            )
            p_frun.add_argument("--json", action="store_true")

            p_fimp = fetch_sub.add_parser("import-bundle")
            p_fimp.add_argument("system", help="来源 ERP 系统代号或中文名")
            p_fimp.add_argument("--tenant", default="default", help="本机租户代号")
            p_fimp.add_argument(
                "--dir", type=Path, dest="bundle_dir", required=True, help="含三表 CSV 的目录"
            )
            p_fimp.add_argument("--dry-run", action="store_true")
            p_fimp.add_argument("--allow-blocked", action="store_true")
            p_fimp.add_argument("--json", action="store_true")
        if name == "serve":
            command.add_argument("--local-tenant")
            command.add_argument("--local-user", default="owner")
            command.add_argument(
                "--local-role", choices=["boss", "finance", "ops", "scm", "sales"], default="boss"
            )
            command.add_argument("--port", type=int, default=8000)
            command.add_argument("--host", default="127.0.0.1")
            command.add_argument(
                "--lan",
                action="store_true",
                help="局域网监听模式（等价于 --host 0.0.0.0，强制触发口令与密钥强检）",
            )
        if name == "ontology":
            ont_sub = command.add_subparsers(dest="ont_command", required=True)
            p_insp = ont_sub.add_parser("inspect")
            p_insp.add_argument("--tenant", required=True)
            p_insp.add_argument("--role", default="boss")
            p_insp.add_argument("--json", action="store_true")

            p_lint = ont_sub.add_parser("lint")
            p_lint.add_argument("--tenant", required=True)
            p_lint.add_argument("--role", default="boss")
            p_lint.add_argument("--source-system", default="default")
            p_lint.add_argument("--mapping", type=Path)

            p_imp = ont_sub.add_parser("import")
            p_imp.add_argument(
                "kind", choices=["dimensions", "packs", "aliases", "attributes", "parties"]
            )
            p_imp.add_argument("file", type=Path)
            p_imp.add_argument("--tenant", required=True)
            p_imp.add_argument("--actor", default="owner")
            p_imp.add_argument("--evidence", default="表格导入")
            p_imp.add_argument("--source-system", default="default")
            p_imp.add_argument("--dim-key", default="route")
            p_imp.add_argument("--sheet")

            p_reb = ont_sub.add_parser("rebuild")
            p_reb.add_argument("--tenant", required=True)
            p_reb.add_argument("--force", action="store_true")

            p_imp_pg = ont_sub.add_parser("import-events-to-pg")
            p_imp_pg.add_argument("--tenant", required=True)

            p_reb_pg = ont_sub.add_parser("rebuild-pg")
            p_reb_pg.add_argument("--tenant", required=True)
            p_reb_pg.add_argument("--force-empty-rebuild", action="store_true")

            p_exp_ev = ont_sub.add_parser("export-events")
            p_exp_ev.add_argument("out_file", type=Path)
            p_exp_ev.add_argument("--tenant", required=True)
            p_exp_ev.add_argument("--role", default="boss")
            p_exp_ev.add_argument("--overwrite", action="store_true")

            p_prev_ab = ont_sub.add_parser("preview-assignment-backfill")
            p_prev_ab.add_argument("--tenant", required=True)
            p_prev_ab.add_argument("--role", default="boss")

            p_sync_r = ont_sub.add_parser("sync-roles")
            p_sync_r.add_argument("--tenant", required=True)
            p_sync_r.add_argument("--role", default="boss")
            p_sync_r.add_argument("--actor", default="owner")

            p_rep = ont_sub.add_parser("replay-quarantine")
            p_rep.add_argument("--tenant", required=True)
            p_rep.add_argument("--on-frozen", choices=["disclose", "raise"], default="disclose")

            p_exp = ont_sub.add_parser("export")
            p_exp.add_argument("out_dir", type=Path)
            p_exp.add_argument("--tenant", required=True)

            p_mig = ont_sub.add_parser("migrate-catalog")
            p_mig.add_argument("mapping_path", type=Path)
            p_mig.add_argument("--tenant", required=True)
            p_mig.add_argument("--source-system", default="default")
            p_mig.add_argument("--actor", default="owner")

            p_con = ont_sub.add_parser("concept")
            con_sub = p_con.add_subparsers(dest="concept_action", required=True)
            p_cset = con_sub.add_parser("set")
            p_cset.add_argument("concept_key")
            p_cset.add_argument("param_key")
            p_cset.add_argument("json_value")
            p_cset.add_argument("--tenant", required=True)
            p_cset.add_argument("--actor", default="owner")
            p_cset.add_argument("--evidence", default="概念参数确认")
            p_cset.add_argument("--scope", default="ALL")

            p_sc = ont_sub.add_parser("scenario")
            sc_sub = p_sc.add_subparsers(dest="scenario_action", required=True)
            for act in ("enable", "disable"):
                ps = sc_sub.add_parser(act)
                ps.add_argument("template_id")
                ps.add_argument("--tenant", required=True)
                ps.add_argument("--title")
                ps.add_argument("--params", default="{}")
                ps.add_argument("--actor", default="owner")

            p_disc = ont_sub.add_parser("discover")
            p_disc.add_argument("--tenant", required=True)
            p_disc.add_argument("--role", default="boss")
            p_disc.add_argument("--focus", choices=["quarantine", "merges", "links", "parties"])
            p_disc.add_argument("--limit", type=int, default=10)
            p_disc.add_argument("--json", action="store_true")

            p_pv = ont_sub.add_parser("preview-rule")
            p_pv.add_argument("rule_spec")
            p_pv.add_argument("--tenant", required=True)
            p_pv.add_argument("--role", default="boss")
            p_pv.add_argument("--sample-size", type=int, default=10)
            p_pv.add_argument("--json", action="store_true")

            p_cr = ont_sub.add_parser("confirm-rule")
            p_cr.add_argument("rule_id_or_spec")
            p_cr.add_argument("rule_spec", nargs="?", default=None)
            p_cr.add_argument("--rule-id", dest="explicit_rule_id", default=None)
            p_cr.add_argument("--tenant", required=True)
            p_cr.add_argument("--role", default="boss")
            p_cr.add_argument("--by", default="owner")
            p_cr.add_argument("--evidence", required=True, help="必填：经办人确认依据")

            p_rr = ont_sub.add_parser("revoke-rule")
            p_rr.add_argument("rule_id")
            p_rr.add_argument("--tenant", required=True)
            p_rr.add_argument("--role", default="boss")
            p_rr.add_argument("--rule-version", type=int)
            p_rr.add_argument("--by", default="owner")
            p_rr.add_argument("--reason", default="规则误判撤销")

            p_cf = ont_sub.add_parser("confirm")
            p_cf.add_argument("link_type")
            p_cf.add_argument("payload_json")
            p_cf.add_argument("--tenant", required=True)
            p_cf.add_argument("--role", default="boss")
            p_cf.add_argument("--by", default="owner")
            p_cf.add_argument("--evidence", default="人工实例确认")

            p_rj = ont_sub.add_parser("reject")
            p_rj.add_argument("link_type")
            p_rj.add_argument("from_key")
            p_rj.add_argument("to_key")
            p_rj.add_argument("--basis", default="")
            p_rj.add_argument("--tenant", required=True)
            p_rj.add_argument("--role", default="boss")
            p_rj.add_argument("--by", default="owner")
            p_rj.add_argument("--reason", default="人工确认非同一实体")

            p_att = ont_sub.add_parser("attribute")
            p_att.add_argument("--tenant", required=True)
            p_att.add_argument("--current", required=True, help="START:END")
            p_att.add_argument("--baseline", required=True, help="START:END")
            p_att.add_argument("--sku")
            p_att.add_argument("--dim-key")
            p_att.add_argument("--node")
            p_att.add_argument("--role", default="boss")
            p_att.add_argument("--user", default="owner")
            p_att.add_argument("--json", action="store_true")

            p_tf = ont_sub.add_parser("tag-fact")
            p_tf.add_argument("fact_id", type=int)
            p_tf.add_argument("skus", nargs="+")
            p_tf.add_argument("--tenant", required=True)
            p_tf.add_argument("--role", default="boss")
        if name == "v2":
            v2_sub = command.add_subparsers(dest="v2_command", required=True)

            p_cc = v2_sub.add_parser("compile-config")
            p_cc.add_argument("--tenant", required=True)
            p_cc.add_argument("--answers", required=True)
            p_cc.add_argument("--out", required=True)
            p_cc.add_argument("--probe", default=None)
            p_cc.add_argument("--as-of", default=None)
            p_cc.add_argument("--evidence-ref", action="append", default=[])
            p_cc.add_argument("--signoff-owner", action="append", default=[])

            p_ex = v2_sub.add_parser("explain-config")
            p_ex.add_argument("--tenant-dir", required=True)
            p_ex.add_argument("--role", required=True)
            p_ex.add_argument("--allowed-root", default=None)

            p_cd = v2_sub.add_parser("check-dirty")
            p_cd.add_argument("--tenant", required=True)
            p_cd.add_argument("--as-of", default=None)
            p_cd.add_argument("--role", default="ops")
            p_cd.add_argument("--user", default="cli-ops")
            p_cd.add_argument("--json", action="store_true")

            p_sf = v2_sub.add_parser("safety-floor")
            p_sf.add_argument("--tenant", required=True)
            p_sf.add_argument("--as-of", default=None)
            p_sf.add_argument("--role", default="finance")
            p_sf.add_argument("--user", default="cli-fin")
            p_sf.add_argument("--json", action="store_true")

            p_ta = v2_sub.add_parser("today-actions")
            p_ta.add_argument("--tenant", required=True)
            p_ta.add_argument("--role", required=True)
            p_ta.add_argument("--user", required=True)
            p_ta.add_argument("--as-of", default=None)
            p_ta.add_argument("--cap", type=int, default=3)
            p_ta.add_argument("--json", action="store_true")

            p_wf = v2_sub.add_parser("waterfall")
            p_wf.add_argument("--tenant", required=True)
            p_wf.add_argument("--baseline", required=True)
            p_wf.add_argument("--current", required=True)
            p_wf.add_argument("--split", default="brand_x_channel")
            p_wf.add_argument("--role", default="finance")
            p_wf.add_argument("--user", default="cli-fin")
            p_wf.add_argument("--json", action="store_true")

            p_ev = v2_sub.add_parser("eval")
            p_ev.add_argument("--seed", type=int, default=2026)
            p_ev.add_argument("--json", action="store_true")

            p_vc = v2_sub.add_parser("validate-cards")
            p_vc.add_argument("--strategy-file", default=None)
            p_vc.add_argument("--insight-file", default=None)
            p_vc.add_argument("--as-of", default=None)

            p_ec = v2_sub.add_parser("expiry-clearance")
            p_ec.add_argument("--tenant", required=True)
            p_ec.add_argument("--as-of", default=None)
            p_ec.add_argument("--role", default="finance")
            p_ec.add_argument("--user", default="cli-fin")
            p_ec.add_argument("--json", action="store_true")

            p_wi = v2_sub.add_parser("whatif-sandbox")
            p_wi.add_argument("--tenant", required=True)
            p_wi.add_argument("--period", required=True)
            p_wi.add_argument("--price-bps", type=int, default=0)
            p_wi.add_argument("--gift-ratio", default="0")
            p_wi.add_argument("--promo-cents", type=int, default=0)
            p_wi.add_argument("--commission-bps", type=int, default=0)
            p_wi.add_argument("--category", default=None)
            p_wi.add_argument("--role", default="boss")
            p_wi.add_argument("--user", default="cli-boss")
            p_wi.add_argument("--json", action="store_true")

            p_sr = v2_sub.add_parser("shadow-report")
            p_sr.add_argument("--tenant", required=True)
            p_sr.add_argument("--period", required=True)
            p_sr.add_argument("--role", default="finance")
            p_sr.add_argument("--user", default="cli-fin")
            p_sr.add_argument("--json", action="store_true")

            p_ab = v2_sub.add_parser("blind-ab")
            p_ab.add_argument("--pack-id", required=True)
            p_ab.add_argument("--pairs-file", required=True)
            p_ab.add_argument("--ratings-file", default=None)
            p_ab.add_argument("--created-date", default=None)
            p_ab.add_argument("--expected-manifest-sha256", default=None)
            p_ab.add_argument("--seed", type=int, default=2026)
            p_ab.add_argument("--json", action="store_true")

            p_dm = v2_sub.add_parser("diagnose-mechanism")
            p_dm.add_argument("--case-id", default=None)
            p_dm.add_argument("--cases-file", default=None)
            p_dm.add_argument("--tenant", default=None)
            p_dm.add_argument("--store", default=None)
            p_dm.add_argument("--sku", default=None)
            p_dm.add_argument("--pack-key", default=None)
            p_dm.add_argument("--channel", default="catering_qr_menu")
            p_dm.add_argument("--start", default=None)
            p_dm.add_argument("--end", default=None)
            p_dm.add_argument("--terminal-file", default=None)
            p_dm.add_argument("--label", default=None)
            p_dm.add_argument("--role", default="boss")
            p_dm.add_argument("--user", default="cli-boss")
            p_dm.add_argument("--json", action="store_true")

            p_db = v2_sub.add_parser("diagnose-benchmark")
            p_db.add_argument("--cases-file", default=None)
            p_db.add_argument("--mechanism-cases-file", default=None)
            p_db.add_argument("--json", action="store_true")

            p_gs = v2_sub.add_parser("growth-skills")
            p_gs.add_argument("--json", action="store_true")

            p_dg = v2_sub.add_parser("diagnose-growth")
            p_dg.add_argument(
                "--skill",
                required=True,
                choices=[
                    "whitespace",
                    "hidden-churn",
                    "credit-stuffing",
                    "people-supply",
                    "sellable_not_sold_whitespace",
                    "apparent_churn_hidden_blocker",
                    "credit_fueled_growth_or_stuffing",
                    "sales_org_incentive_supply_diag",
                ],
            )
            p_dg.add_argument("--tenant", required=True)
            p_dg.add_argument("--store", required=True)
            p_dg.add_argument("--sku", default=None)
            p_dg.add_argument("--start", default=None)
            p_dg.add_argument("--end", default=None)
            p_dg.add_argument("--as-of", default=None)
            p_dg.add_argument("--lookback-days", type=int, default=180)
            p_dg.add_argument("--baseline-start", default=None)
            p_dg.add_argument("--baseline-end", default=None)
            p_dg.add_argument("--credit-limit-cents", type=int, default=None)
            p_dg.add_argument(
                "--posture",
                default="unspecified",
                choices=["unspecified", "balanced", "defensive", "offensive"],
            )
            p_dg.add_argument("--label", default=None)
            p_dg.add_argument("--role", default="boss")
            p_dg.add_argument("--user", default="cli-boss")
            p_dg.add_argument("--json", action="store_true")

            p_md = v2_sub.add_parser("meta-diagnose")
            p_md.add_argument("--query", required=True)
            p_md.add_argument("--tenant", required=True)
            p_md.add_argument("--store", required=True)
            p_md.add_argument("--sku", default=None)
            p_md.add_argument("--start", default=None)
            p_md.add_argument("--end", default=None)
            p_md.add_argument("--as-of", default=None)
            p_md.add_argument("--lookback-days", type=int, default=180)
            p_md.add_argument("--baseline-start", default=None)
            p_md.add_argument("--baseline-end", default=None)
            p_md.add_argument("--credit-limit-cents", type=int, default=None)
            p_md.add_argument(
                "--posture",
                default="unspecified",
                choices=["unspecified", "balanced", "defensive", "offensive"],
            )
            p_md.add_argument("--label", default=None)
            p_md.add_argument("--role", default="boss")
            p_md.add_argument("--user", default="cli-boss")
            p_md.add_argument("--json", action="store_true")

            p_fd = v2_sub.add_parser("flywheel-demo")
            p_fd.add_argument("--json", action="store_true")

            p_fr = v2_sub.add_parser("flywheel-run")
            p_fr.add_argument("--tenant", required=True)
            p_fr.add_argument("--as-of", default=None)
            p_fr.add_argument("--min-samples", type=int, default=3)
            p_fr.add_argument("--min-stores", type=int, default=4)
            p_fr.add_argument("--role", default="boss")
            p_fr.add_argument("--user", default="cli-boss")
            p_fr.add_argument("--json", action="store_true")

            p_ec = v2_sub.add_parser("evolution-card")
            p_ec.add_argument("--tenant", required=True)
            p_ec.add_argument("--role", default="boss")
            p_ec.add_argument("--user", default="cli-boss")
            p_ec.add_argument("--json", action="store_true")

            p_pa = v2_sub.add_parser("proposal-approve")
            p_pa.add_argument("--tenant", required=True)
            p_pa.add_argument("--proposal", required=True)
            p_pa.add_argument("--approved-by", default=None)
            p_pa.add_argument("--note", default="")
            p_pa.add_argument("--role", default="boss")
            p_pa.add_argument("--user", default="cli-boss")
            p_pa.add_argument("--json", action="store_true")

            p_pr = v2_sub.add_parser("policy-rollback")
            p_pr.add_argument("--tenant", required=True)
            p_pr.add_argument("--skill", required=True)
            p_pr.add_argument("--reason", default="")
            p_pr.add_argument("--role", default="boss")
            p_pr.add_argument("--user", default="cli-boss")
            p_pr.add_argument("--json", action="store_true")

            p_kb = v2_sub.add_parser("kb-sync-pack")
            p_kb.add_argument("--tenant", required=True)
            p_kb.add_argument("--role", default="boss")
            p_kb.add_argument("--user", default="cli-boss")

            p_kbf = v2_sub.add_parser("kb-feedback-pack")
            p_kbf.add_argument("--tenant", required=True)
            p_kbf.add_argument("--role", default="boss")
            p_kbf.add_argument("--user", default="cli-boss")
            p_kbf.add_argument("--config-dir", default=None)
            p_kbf.add_argument("--export", action="store_true")
            p_kbf.add_argument("--preview-sha256", default="")

            p_cp = v2_sub.add_parser("candidate-proposals")
            p_cp.add_argument("--json", action="store_true")

            p_rb = v2_sub.add_parser("rolling-backtest")
            p_rb.add_argument("--tenant", required=True)
            p_rb.add_argument("--start", default=None)
            p_rb.add_argument("--end", default=None)
            p_rb.add_argument("--train-days", type=int, default=28)
            p_rb.add_argument("--horizon-days", type=int, default=7)
            p_rb.add_argument("--embargo-days", type=int, default=0)
            p_rb.add_argument("--top-k", type=int, default=20)
            p_rb.add_argument("--min-folds", type=int, default=2)
            p_rb.add_argument("--min-samples", type=int, default=5)
            p_rb.add_argument("--scope", default="item", choices=["item", "portfolio"])
            p_rb.add_argument("--max-missing-cost-ratio", default="0.10")
            p_rb.add_argument("--require-returns", action="store_true")
            p_rb.add_argument("--candidate-strategy", default=None)
            p_rb.add_argument("--role", default="boss")
            p_rb.add_argument("--user", default="cli-boss")
            p_rb.add_argument("--json", action="store_true")
        if name == "users":
            u_sub = command.add_subparsers(dest="users_command", required=True)

            p_ul = u_sub.add_parser("list")
            p_ul.add_argument(
                "--tenant", default=None, help="可选：缺省自动列出单租户或全部租户账号"
            )
            p_ul.add_argument("--json", action="store_true")

            p_uc = u_sub.add_parser("create")
            p_uc.add_argument("--tenant", required=True)
            p_uc.add_argument("--username", required=True)
            p_uc.add_argument("--display-name", required=True)
            p_uc.add_argument(
                "--role",
                required=True,
                choices=["boss", "admin", "finance", "ops", "scm", "sales"],
            )
            p_uc.add_argument("--sales-rep-id", default=None)
            p_uc.add_argument("--password", default=None)
            p_uc.add_argument("--password-env", default=None)
            p_uc.add_argument("--must-change", action="store_true")
            p_uc.add_argument("--json", action="store_true")

            p_ur = u_sub.add_parser("reset-password")
            p_ur.add_argument("--tenant", required=True)
            p_ur.add_argument("--username", required=True)
            p_ur.add_argument("--password", default=None)
            p_ur.add_argument("--password-env", default=None)
            p_ur.add_argument("--no-must-change", action="store_true")
            p_ur.add_argument("--json", action="store_true")

            for act in ("disable", "enable", "revoke-sessions"):
                p_ua = u_sub.add_parser(act)
                p_ua.add_argument("--tenant", required=True)
                p_ua.add_argument("--username", required=True)
                p_ua.add_argument("--json", action="store_true")

            p_ut = u_sub.add_parser("create-token")
            p_ut.add_argument("--tenant", required=True)
            p_ut.add_argument("--username", required=True)
            p_ut.add_argument("--label", default="readonly_mcp")
            p_ut.add_argument("--ttl-days", type=int, default=90)
            p_ut.add_argument("--json", action="store_true")
        if name == "update":
            upd_sub = command.add_subparsers(dest="update_command", required=True)

            p_uchk = upd_sub.add_parser("check")
            p_uchk.add_argument("--manifest-url", default=None)
            p_uchk.add_argument("--mirror-url", default=None)
            p_uchk.add_argument("--json", action="store_true")

            p_uapp = upd_sub.add_parser("apply")
            p_uapp.add_argument("--manifest-url", default=None)
            p_uapp.add_argument("--mirror-url", default=None)
            p_uapp.add_argument("--backup-dir", type=Path, default=None)
            p_uapp.add_argument("--dry-run", action="store_true")
            p_uapp.add_argument("--json", action="store_true")
        if name == "mcp-serve":
            command.add_argument(
                "--transport",
                choices=["stdio", "streamable-http"],
                default="stdio",
                help=(
                    "MCP 传输方式：本机 WorkBuddy 零网络直选用 stdio，"
                    "局域网/隧道用 streamable-http"
                ),
            )
            command.add_argument("--host", default="127.0.0.1")
            command.add_argument("--port", type=int, default=8100)
            command.add_argument("--web-base-url", default="http://127.0.0.1:8000")
        if name == "geo":
            geo_sub = command.add_subparsers(dest="geo_command", required=True)
            p_gd = geo_sub.add_parser("doctor")
            p_gd.add_argument("--json", action="store_true")

            p_gs = geo_sub.add_parser("scan-area")
            p_gs.add_argument("--tenant", required=True)
            p_gs.add_argument(
                "--bbox",
                required=True,
                help="经纬度范围 lng_min,lat_min,lng_max,lat_max",
            )
            p_gs.add_argument("--apply", action="store_true")
            p_gs.add_argument("--dry-run", action="store_true")
            p_gs.add_argument("--json", action="store_true")

            p_gb = geo_sub.add_parser("build-lists")
            p_gb.add_argument("--tenant", required=True)
            p_gb.add_argument("--as-of", default=None, help="截止日期 YYYY-MM-DD（默认今日）")
            p_gb.add_argument("--json", action="store_true")
        if name == "open-cockpit":
            command.add_argument(
                "--tenant", default="default", help="企业账套标识（默认自动探测或 default）"
            )
            command.add_argument(
                "--host", default="127.0.0.1", help="仅限本机回环地址（默认 127.0.0.1）"
            )
            command.add_argument(
                "--port", type=int, default=8000, help="本地看板服务端口（默认 8000）"
            )
            command.add_argument(
                "--ttl", type=int, default=60, help="一次性直达票据有效期秒数（15~120，默认 60）"
            )
            command.add_argument(
                "--no-open", action="store_true", help="仅生成一次性直达链接，不自动拉起浏览器"
            )
            command.add_argument("--json", action="store_true")

    args = parser.parse_args()
    if args.command == "setup-security":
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

    from shangmao.instance_env import (
        RuntimeEnvError,
        load_instance_runtime_env,
        should_autoload_runtime_env,
    )

    if should_autoload_runtime_env():
        try:
            load_instance_runtime_env(explicit_config_dir=args.config_dir)
        except RuntimeEnvError as exc:
            parser.exit(2, f"加载实例运行时配置失败：{exc}\n")

    if args.command == "geo":
        return _run_geo_cmd(args, parser)
    if args.command == "doctor":
        return doctor(args.config_dir)
    if args.command == "db":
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
    if args.command == "users":
        return _run_users_cmd(args, parser)
    if args.command == "open-cockpit":
        return _run_open_cockpit_cmd(args, parser)
    from shangmao.config import config_directory, template_dir
    from shangmao.instance import init_instance, template_digest

    folder = config_directory(args.config_dir)
    if args.command == "update":
        return _run_update_cmd(args, folder, parser)
    if args.command == "fetch":
        return _run_fetch_cmd(args, folder, parser)
    if args.command == "mcp-serve":
        from shangmao.mcp_server.server import run_mcp_server

        return run_mcp_server(
            transport=args.transport,
            host=args.host,
            port=args.port,
            web_base_url=args.web_base_url,
            config_dir=folder,
        )
    if args.command == "init":
        if folder == template_dir() and args.config_dir is None and not os.getenv("SHANGMAO_HOME"):
            folder = Path.home() / ".shangmao"
        init_instance(folder)
        if getattr(args, "migrate", False):
            from shangmao.db.migrations import upgrade_database

            try:
                head = upgrade_database("head")
                print(f"数据库迁移已完成（head={head}）", flush=True)
            except Exception as exc:
                parser.exit(2, f"数据库迁移失败：{exc}\n")
    if not getattr(args, "json", False):
        print(f"配置目录 {folder}", flush=True)
    manifest = folder / "manifest.json"
    if (
        manifest.is_file()
        and json.loads(manifest.read_text(encoding="utf-8"))["template_hash"] != template_digest()
    ):
        print("模板已更新。请核对实例与模板的差异；直接修改包内模板会在升级时被覆盖。")
    if args.command == "ontology":
        return _run_ontology_cmd(args, folder, parser)
    if args.command == "connectors":
        return _run_connectors_cmd(args, folder, parser)
    if args.command == "v2":
        return _run_v2_cmd(args, folder, parser)
    if args.command in {"mapping", "import"}:
        from shangmao.connectors.manifest import discover_connectors
        from shangmao.connectors.runner import run_file_import_connector
        from shangmao.db.session import owner_session
        from shangmao.demo import DEMO_TENANT
        from shangmao.ingest.source_reader import file_rows, load_mapping, read_package
        from shangmao.ingest.tabular_importer import import_package, precheck_package

        try:
            if args.command == "mapping":
                tables = load_mapping(args.path)
                present_count = 0
                for name, table in tables.items():
                    line = f"{name} " + " ".join(f"{c}=已映射" for c in table.columns)
                    if args.source_dir is not None:
                        fpath = args.source_dir / table.file
                        if fpath.is_file():
                            rows = file_rows(fpath, table.sheet)
                            data_rows = sum(1 for r in rows[table.header_row :] if any(r))
                            line += f" [有文件: {data_rows}行]"
                            present_count += 1
                        else:
                            line += " [无文件]"
                    print(line)
                if args.source_dir is not None:
                    print(f"汇总：声明 {len(tables)} 表 / 目录存在 {present_count} 表")
                return 0
            if args.tenant == DEMO_TENANT:
                raise ValueError("演示租户保留给合成种子，请指定企业租户")
            discovered = discover_connectors(folder)
            if args.connector:
                conn = discovered.get(args.connector)
                if conn is None:
                    raise ValueError("未找到这个来源配置，请运行 smb connectors")
                if conn.kind == "manifest":
                    assert conn.manifest is not None
                    if conn.manifest.mode != "file_import":
                        raise ValueError(
                            f"连接器 {args.connector} 为 {conn.manifest.mode} 模式，"
                            "请使用 smb connectors run"
                        )
                    if args.dry_run:
                        res = run_file_import_connector(
                            conn.path,
                            source_dir=args.directory,
                            tenant_id=args.tenant,
                            dry_run=True,
                            quarantine_unresolved=args.quarantine_unresolved,
                            selected_tables=args.table,
                            source_system=args.source_system,
                            session=None,
                        )
                    else:
                        with owner_session() as session:
                            res = run_file_import_connector(
                                conn.path,
                                source_dir=args.directory,
                                tenant_id=args.tenant,
                                dry_run=False,
                                quarantine_unresolved=args.quarantine_unresolved,
                                selected_tables=args.table,
                                source_system=args.source_system,
                                session=session,
                            )
                    if not res.report.allows_business_conclusions():
                        parser.exit(
                            2,
                            "契约校验未通过:\n" + "\n".join(res.report.blocking_errors) + "\n",
                        )
                    payload_out: dict[str, Any] = {
                        "dry_run": args.dry_run,
                        "contract_status": res.report.contract_status,
                        "明细行": res.report.row_counts,
                        "跳过合计": res.skipped_subtotals,
                    }
                    if res.import_summary is not None:
                        payload_out.update(
                            {
                                "批次": res.import_summary.batch_id,
                                "重导": res.import_summary.skipped_as_duplicate,
                                "挂起": res.import_summary.quarantined_rows,
                                "挂起原因": res.import_summary.quarantine_reasons,
                            }
                        )
                    print(json.dumps(payload_out, ensure_ascii=False))
                    return 0
                mapping_path = conn.path
            else:
                default_mapping = folder / "erp_mapping.yaml"
                if folder == template_dir():
                    default_mapping = folder / "customers/_template/erp_mapping.yaml"
                mapping_path = args.mapping or default_mapping

            mapping = load_mapping(mapping_path)
            package, skipped = read_package(
                args.directory,
                mapping,
                args.tenant,
                args.table,
                source_system=args.source_system,
                defer_catalog_check=args.quarantine_unresolved,
            )
            if args.dry_run:
                precheck_package(package)
                print(
                    json.dumps(
                        {
                            "dry_run": True,
                            "明细行": {k: len(v) for k, v in package.tables.items()},
                            "跳过合计": skipped,
                        },
                        ensure_ascii=False,
                    )
                )
                return 0
            with owner_session() as session:
                result = import_package(
                    session,
                    package,
                    quarantine_unresolved=args.quarantine_unresolved,
                    fallback_catalog=mapping.catalog if args.quarantine_unresolved else None,
                )
            print(
                json.dumps(
                    {
                        "批次": result.batch_id,
                        "重导": result.skipped_as_duplicate,
                        "明细行": result.rows_per_table,
                        "跳过合计": skipped,
                        "挂起": result.quarantined_rows,
                        "挂起原因": result.quarantine_reasons,
                    },
                    ensure_ascii=False,
                )
            )
        except (OSError, ValueError) as exc:
            parser.exit(2, f"{exc}\n请核对 smb mapping check <映射路径> 和来源表头。\n")
    if args.command == "seed-demo":
        from sqlalchemy.orm import Session

        from shangmao.db.engine import owner_engine
        from shangmao.demo import seed_demo

        with Session(owner_engine()) as session, session.begin():
            print(f"合成演示批次 {seed_demo(session)}")
    if args.command == "serve":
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

        allowed_hosts: list[str] | None = None
        if not is_loopback_host(effective_host):
            allowed_hosts = build_lan_allowed_hosts(config_dir=folder)

        if args.port:
            print(f"工作台 http://{effective_host}:{args.port}/", flush=True)
            if not is_loopback_host(effective_host):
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
        )
    return 0


def _run_geo_cmd(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """执行 smb geo doctor / scan-area / build-lists（V22-WO-02）。"""
    from datetime import date

    from shangmao.db.engine import app_engine
    from shangmao.db.session import rls_session
    from shangmao.geo import (
        AmapClient,
        AmapNotConfiguredError,
        GeoPoint,
        collect_grid_prior,
        doctor_check_amap,
        estimate_grid_scan_cost,
        match_poi_against_customers,
        persist_blank_prospect,
        scan_polygon_adaptive,
        upsert_grid_prior,
    )
    from shangmao.geo.amap_client import load_amap_monthly_cap_from_env
    from shangmao.sales.local_fallback_lists import build_and_persist_local_offline_lists

    cmd = args.geo_command
    if cmd == "doctor":
        info = doctor_check_amap()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if cmd == "scan-area":
        parts = [p.strip() for p in str(args.bbox).split(",")]
        if len(parts) != 4:
            parser.error("--bbox 必须为 lng_min,lat_min,lng_max,lat_max 四个数值")
        lng_min, lat_min, lng_max, lat_max = (float(p) for p in parts)
        if lng_min >= lng_max or lat_min >= lat_max:
            parser.error("--bbox 范围无效：最小值必须小于最大值")
        # 粗估采样点：按 500m 网格覆盖估算调用次数
        sample_pts: list[GeoPoint] = []
        lat_cur = lat_min
        while lat_cur <= lat_max:
            lng_cur = lng_min
            while lng_cur <= lng_max:
                sample_pts.append(GeoPoint(lng=lng_cur, lat=lat_cur))
                lng_cur += 0.0052
            lat_cur += 0.0045
        est = estimate_grid_scan_cost(sample_pts, monthly_cap=load_amap_monthly_cap_from_env())
        if args.dry_run or not args.apply:
            print(
                json.dumps(
                    {
                        "mode": "dry_run",
                        "unique_grid_count": est.unique_grid_count,
                        "estimated_calls": est.estimated_calls,
                        "fits_monthly_cap": est.fits_monthly_cap,
                        "monthly_cap": est.monthly_cap,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        try:
            client = AmapClient()
        except AmapNotConfiguredError as exc:
            parser.exit(2, f"{exc}\n")
        pois = scan_polygon_adaptive(client, lng_min, lat_min, lng_max, lat_max)
        grids_touched: set[str] = set()
        prospect_count = 0
        with rls_session(args.tenant, "cli-geo", "admin", engine=app_engine()) as session:
            for poi in pois:
                dec = match_poi_against_customers(poi, [])
                if dec is None:
                    continue
                if dec.grid_key and dec.grid_key not in grids_touched:
                    fb, cb = collect_grid_prior(client, dec.grid_key)
                    upsert_grid_prior(session, args.tenant, dec.grid_key, fb, cb)
                    grids_touched.add(dec.grid_key)
                if dec.status == "blank_prospect":
                    persist_blank_prospect(
                        session,
                        args.tenant,
                        decision=dec,
                        poi_name=str(poi.get("name") or "未命名门店"),
                    )
                    prospect_count += 1
        print(
            json.dumps(
                {
                    "mode": "apply",
                    "amap_calls_used": client.call_count,
                    "grids_updated": len(grids_touched),
                    "prospects_upserted": prospect_count,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if cmd == "build-lists":
        as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()
        with rls_session(args.tenant, "cli-geo", "boss", engine=app_engine()) as session:
            summary = build_and_persist_local_offline_lists(session, args.tenant, as_of)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    return 0


class _UvicornSigRedactFilter:
    """脱敏 uvicorn 访问日志中的 /d?...sig= 一次性签名，防止本地回执落盘令牌。"""

    def __init__(self) -> None:
        import re

        self._sig_re = re.compile(r"([?&]sig=)[^&\s\"']+")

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


if __name__ == "__main__":
    raise SystemExit(main())
