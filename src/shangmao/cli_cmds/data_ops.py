"""CLI 数据接入、抓取器、连接器、映射导入、商贸本体与地理雷达命令处理器。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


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
            print(json.dumps({"imported_events": cnt, "log": str(log_path)}, ensure_ascii=False))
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
            json.dumps({"exported_events": cnt, "out_file": str(args.out_file)}, ensure_ascii=False)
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
        print(json.dumps({"rule_id": args.rule_id, "revoked_links": rev_cnt}, ensure_ascii=False))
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

        allow_confirmed_update = bool(getattr(args, "allow_confirmed_update", False))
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
                allow_confirmed_update=allow_confirmed_update,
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
                    allow_confirmed_update=allow_confirmed_update,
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
            src_dir_resolved = res.report.reconciliation_receipt.get("source_dir") or (
                str(args.source_dir.resolve()) if args.source_dir else "-"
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
                batches = (
                    s.execute(
                        text(
                            "SELECT batch_id, exporter_name, data_cutoff_at::text"
                            " FROM sync_batches WHERE tenant_id = :t ORDER BY batch_id"
                        ),
                        {"t": args.tenant},
                    )
                    .mappings()
                    .all()
                )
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


def _run_fetch_cmd(args: argparse.Namespace, folder: Path, parser: argparse.ArgumentParser) -> int:
    """统一内置 ERP 自动抓取命令族（smb fetch list / login / run / import-bundle）。"""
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
        if getattr(args, "json", False):
            print(json.dumps({"fetchers": items}, ensure_ascii=False, indent=2))
        else:
            print(f"已内置 {len(items)} 个 ERP 只读抓取器（支持中文别名直接调用）：")
            for item in items:
                sess = item["session"]
                if sess["has_session"] and sess["valid"]:
                    rem = sess.get("remaining_days")
                    sess_txt = f"已登录（剩余约 {rem} 天）" if rem is not None else "已缓存有效会话"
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
        def _read_stdin_text() -> str:
            buf = getattr(sys.stdin, "buffer", None)
            if buf is not None:
                raw_bytes = bytes(buf.read())
                for enc in ("utf-8-sig", "gb18030"):
                    try:
                        return raw_bytes.decode(enc)
                    except UnicodeDecodeError:
                        continue
                return raw_bytes.decode("utf-8-sig", errors="replace")
            return sys.stdin.read().lstrip("\ufeff")

        if use_token_stdin:
            if sys.stdin.isatty():
                parser.exit(
                    2,
                    "--token-stdin 需要通过管道传入令牌，例如："
                    "pbpaste | uv run smb fetch login zhoupu --token-stdin\n",
                )
            raw_token = _read_stdin_text().strip()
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
            raw_stdin = _read_stdin_text().strip()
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
        allow_confirmed_update = bool(getattr(args, "allow_confirmed_update", False))
        if args.evidence_out is not None:
            from shangmao.connectors.zhoupu_evidence import write_zhoupu_evidence

            if (
                spec.system_id != "zhoupu"
                or not args.dry_run
                or allow_blocked
                or allow_confirmed_update
            ):
                parser.exit(2, "--evidence-out 仅用于舟谱 --dry-run，不允许放行阻断或更新旧单。\n")
            try:
                summary = write_zhoupu_evidence(
                    args.bundle_dir, args.evidence_out, spec=spec, tenant_id=args.tenant
                )
            except FileExistsError:
                parser.exit(2, "--evidence-out 目标已存在，请指定新文件。\n")
            except OSError:
                parser.exit(2, "--evidence-out 读写失败，请检查目录和权限。\n")
            except ValueError:
                parser.exit(2, "--evidence-out 不能写入标准包输入文件，请另选清单路径。\n")
            if args.json:
                print(json.dumps(summary, ensure_ascii=False))
            else:
                print(summary["message"])
            return 0 if summary["ok"] else 2
        try:
            if args.dry_run:
                result = import_existing_bundle(
                    args.bundle_dir,
                    system=spec.system_id,
                    tenant_id=args.tenant,
                    session=None,
                    dry_run=True,
                    allow_blocked=allow_blocked,
                    allow_confirmed_update=allow_confirmed_update,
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
                        allow_confirmed_update=allow_confirmed_update,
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
            for diff in result.backfill_diffs:
                print(f"DIFF  {diff}")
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
            allow_confirmed_update=bool(getattr(args, "allow_confirmed_update", False)),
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
            for diff in result.backfill_diffs:
                print(f"DIFF  {diff}")
            for w in result.warnings:
                print(f"WARN  {w}")
        return 0 if result.ok else 2

    return 2


def _run_geo_cmd(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """执行 smb geo doctor / scan-area / build-lists（V22-WO-02）。"""
    from datetime import date

    from sqlalchemy import text

    from shangmao.config import config_directory
    from shangmao.db.engine import app_engine
    from shangmao.db.session import rls_session
    from shangmao.geo import (
        AmapClient,
        AmapNotConfiguredError,
        AmapQuotaExceededError,
        AmapZeroEgressBlockedError,
        ExistingStoreGeo,
        GeoPoint,
        collect_grid_prior,
        doctor_check_amap,
        estimate_grid_scan_cost,
        estimate_polygon_scan_max_calls,
        match_poi_against_customers,
        persist_blank_prospect,
        scan_polygon_adaptive,
        upsert_grid_prior,
    )
    from shangmao.geo.amap_client import load_amap_monthly_cap_from_env, read_amap_monthly_usage
    from shangmao.sales.local_fallback_lists import build_and_persist_local_offline_lists
    from shangmao.security.egress import is_zero_egress_locked

    raw_cfg_dir = getattr(args, "config_dir", None)
    folder = config_directory(Path(raw_cfg_dir)) if raw_cfg_dir is not None else None
    cmd = args.geo_command
    if cmd == "doctor":
        info = doctor_check_amap(tenant_id=getattr(args, "tenant", None), config_dir=folder)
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
        monthly_cap = load_amap_monthly_cap_from_env()
        try:
            used_month = read_amap_monthly_usage(config_dir=folder)
        except AmapQuotaExceededError as exc:
            print(
                json.dumps(
                    {
                        "mode": "quota_exceeded",
                        "amap_calls_used": 0,
                        "monthly_cap": monthly_cap,
                        "reason": str(exc),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2
        est = estimate_grid_scan_cost(
            sample_pts,
            monthly_cap=monthly_cap,
            polygon_scan_calls=estimate_polygon_scan_max_calls(),
            used_this_month=used_month,
        )
        if args.dry_run or not args.apply:
            print(
                json.dumps(
                    {
                        "mode": "dry_run",
                        "unique_grid_count": est.unique_grid_count,
                        "estimated_calls": est.estimated_calls,
                        "used_this_month": est.used_this_month,
                        "remaining_monthly_cap": est.remaining_monthly_cap,
                        "fits_monthly_cap": est.fits_monthly_cap,
                        "monthly_cap": est.monthly_cap,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        locked, lock_reason = is_zero_egress_locked(args.tenant, folder)
        if locked:
            print(
                json.dumps(
                    {
                        "mode": "blocked_zero_egress",
                        "amap_calls_used": 0,
                        "grids_updated": 0,
                        "prospects_upserted": 0,
                        "reason": lock_reason,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2
        try:
            client = AmapClient(tenant_id=args.tenant, config_dir=folder)
        except AmapZeroEgressBlockedError as exc:
            parser.exit(2, f"{exc}\n")
        except AmapNotConfiguredError as exc:
            parser.exit(2, f"{exc}\n")
        try:
            pois = scan_polygon_adaptive(client, lng_min, lat_min, lng_max, lat_max)
        except AmapQuotaExceededError as exc:
            print(
                json.dumps(
                    {
                        "mode": "quota_exceeded",
                        "amap_calls_used": client.call_count,
                        "grids_updated": 0,
                        "prospects_upserted": 0,
                        "ambiguous_review_count": 0,
                        "reason": str(exc),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2
        grids_touched: set[str] = set()
        prospect_count = 0
        ambiguous_count = 0
        quota_error_msg: str | None = None
        with rls_session(args.tenant, "cli-geo", "admin", engine=app_engine()) as session:
            existing_rows = (
                session.execute(
                    text(
                        """
                        SELECT
                            c.customer_id,
                            c.name,
                            c.customer_role,
                            MAX(el.external_id) FILTER (
                                WHERE el.external_system IN ('amap_poi', 'amap')
                            ) AS amap_poi_id,
                            MAX(sa.rep_user_id) AS rep_user_id
                        FROM std_customers c
                        LEFT JOIN v_canonical_customers v
                          ON v.tenant_id = c.tenant_id AND v.customer_id = c.customer_id
                        LEFT JOIN ont_external_id_links el
                          ON el.tenant_id = c.tenant_id
                         AND el.entity_type = 'customer'
                         AND el.entity_key = v.canonical_key
                         AND el.external_system IN ('amap_poi', 'amap')
                         AND el.status IN ('confirmed_by_rule', 'confirmed_by_instance')
                        LEFT JOIN std_assignments sa
                          ON sa.tenant_id = c.tenant_id
                         AND sa.customer_id = c.customer_id
                         AND (sa.valid_to IS NULL OR sa.valid_to >= CURRENT_DATE)
                        WHERE c.tenant_id = :tid
                          AND c.customer_role IN ('terminal', 'sub_distributor')
                        GROUP BY c.customer_id, c.name, c.customer_role
                        """
                    ),
                    {"tid": args.tenant},
                )
                .mappings()
                .all()
            )
            existing_stores = [
                ExistingStoreGeo(
                    customer_id=int(r["customer_id"]),
                    name=str(r["name"]),
                    format_code="mini_mart",
                    lng=None,
                    lat=None,
                    amap_poi_id=str(r["amap_poi_id"] or ""),
                    assigned_sales_rep_id=(
                        str(r["rep_user_id"]) if r["rep_user_id"] is not None else None
                    ),
                )
                for r in existing_rows
            ]
            for poi in pois:
                dec = match_poi_against_customers(poi, existing_stores)
                if dec is None:
                    continue
                if dec.grid_key and dec.grid_key not in grids_touched:
                    try:
                        fb, cb = collect_grid_prior(client, dec.grid_key)
                    except AmapQuotaExceededError as exc:
                        quota_error_msg = str(exc)
                        break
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
                elif dec.status == "ambiguous_review":
                    ambiguous_count += 1
        if quota_error_msg is not None:
            print(
                json.dumps(
                    {
                        "mode": "quota_exceeded",
                        "amap_calls_used": client.call_count,
                        "grids_updated": len(grids_touched),
                        "prospects_upserted": prospect_count,
                        "ambiguous_review_count": ambiguous_count,
                        "reason": quota_error_msg,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2
        print(
            json.dumps(
                {
                    "mode": "apply",
                    "amap_calls_used": client.call_count,
                    "grids_updated": len(grids_touched),
                    "prospects_upserted": prospect_count,
                    "ambiguous_review_count": ambiguous_count,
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


def _run_mapping_or_import_cmd(
    args: argparse.Namespace, folder: Path, parser: argparse.ArgumentParser
) -> int:
    """执行 smb mapping / smb import 文件映射校验与导入命令。"""
    from shangmao.config import template_dir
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
        allow_confirmed_update = bool(getattr(args, "allow_confirmed_update", False))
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
                        instance_dir=folder,
                        allow_confirmed_update=allow_confirmed_update,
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
                            instance_dir=folder,
                            allow_confirmed_update=allow_confirmed_update,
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
                allow_confirmed_update=allow_confirmed_update,
                config_dir=folder,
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
    except Exception as exc:
        from sqlalchemy.exc import DataError, IntegrityError

        if isinstance(exc, (DataError, IntegrityError)):
            parser.exit(
                2,
                f"入库数据库约束校验失败（{type(exc).__name__}），已整批回滚。\n"
                "请核对源表外键、数值范围与唯一键后重试。\n",
            )
        raise
    return 0
