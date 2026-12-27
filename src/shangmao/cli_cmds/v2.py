"""CLI V2 行业分析、安全带、毛利瀑布、行动闭环、增长诊断与自学习飞轮命令处理器。"""

from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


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
            load_v2_config_or_none,
            render_explanation_sheet,
            write_lock_file,
        )
        from shangmao.v2_config.registry import load_param_registry
        from shangmao.v2_runtime import iter_tenant_v2_lock_candidates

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
        out_dir = Path(args.out)
        discovered_prev_locks: list[Mapping[str, Any]] = []
        seen_lock_dirs: set[Path] = set()
        old_lock_path = out_dir / "effective_config.lock.yaml"
        if old_lock_path.exists() or old_lock_path.is_symlink():
            try:
                loaded_prev = load_v2_config_or_none(out_dir)
            except Exception as exc:
                parser.exit(
                    2,
                    f"既有锁文件 {old_lock_path} 读取/完整性校验失败，"
                    f"拒绝丢弃旧锁编译（{type(exc).__name__}）\n",
                )
            if loaded_prev is None:
                parser.exit(
                    2,
                    f"既有锁文件 {old_lock_path} 损坏或被篡改，拒绝静默丢弃旧锁编译\n",
                )
            prev_tenant = str(loaded_prev.get("tenant_id") or "").strip()
            if prev_tenant != args.tenant:
                parser.exit(
                    2,
                    f"既有锁文件租户 {prev_tenant!r} 与目标租户 {args.tenant!r} 不匹配，拒绝覆盖\n",
                )
            discovered_prev_locks.append(loaded_prev)
            seen_lock_dirs.add(out_dir.resolve())

        # 同时扫描当前实例配置目录中该租户已生效的 V2 参数锁，防止通过 --out 指向新目录绕过单调守卫
        try:
            cfg_root, lock_candidates = iter_tenant_v2_lock_candidates(folder, args.tenant)
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        for label, cand_dir, _fail_without_lock in lock_candidates:
            cand_lock = cand_dir / "effective_config.lock.yaml"
            if not (cand_lock.exists() or cand_lock.is_symlink()):
                continue
            try:
                cand_resolved = cand_dir.resolve()
                cand_resolved.relative_to(cfg_root)
            except (OSError, ValueError) as exc:
                parser.exit(
                    2,
                    f"既有租户锁目录 {cand_dir} 越界或不可解析，拒绝编译（{type(exc).__name__}）\n",
                )
            if cand_resolved in seen_lock_dirs:
                continue
            try:
                loaded_cand = load_v2_config_or_none(cand_resolved, allowed_root=cfg_root)
            except Exception as exc:
                parser.exit(
                    2,
                    f"既有租户锁文件 {cand_lock} 读取/完整性校验失败，"
                    f"拒绝跨目录绕过旧锁编译（{type(exc).__name__}）\n",
                )
            if loaded_cand is None:
                parser.exit(
                    2,
                    f"既有租户锁文件 {cand_lock} 损坏或被篡改，拒绝跨目录绕过旧锁编译\n",
                )
            cand_tenant = str(loaded_cand.get("tenant_id") or "").strip()
            if cand_tenant != args.tenant:
                if label == "root":
                    continue
                parser.exit(
                    2,
                    f"既有租户锁文件 {cand_lock} 租户 {cand_tenant!r} 与目标租户"
                    f" {args.tenant!r} 不匹配，拒绝编译\n",
                )
            discovered_prev_locks.append(loaded_cand)
            seen_lock_dirs.add(cand_resolved)

        try:
            probe_facts = _load_probe_facts(args.probe)
            if not discovered_prev_locks:
                compiled = compile_config(
                    args.tenant,
                    candidates,
                    probe_facts=probe_facts or None,
                    previous_lock=None,
                    available_evidence_refs=frozenset(ev_refs) if ev_refs else None,
                    allowed_signoff_owners=frozenset(signoff_owners) if signoff_owners else None,
                    as_of_date=_parse_cli_date(args.as_of),
                )
            else:
                compiled_first = None
                for prev_lock in discovered_prev_locks:
                    cur_compiled = compile_config(
                        args.tenant,
                        candidates,
                        probe_facts=probe_facts or None,
                        previous_lock=prev_lock,
                        available_evidence_refs=frozenset(ev_refs) if ev_refs else None,
                        allowed_signoff_owners=(
                            frozenset(signoff_owners) if signoff_owners else None
                        ),
                        as_of_date=_parse_cli_date(args.as_of),
                    )
                    if compiled_first is None:
                        compiled_first = cur_compiled
                assert compiled_first is not None
                compiled = compiled_first
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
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
        strategy_file = Path(args.strategy_file) if args.strategy_file else DEFAULT_CARDS_PATH
        from shangmao.paths import v2_insight_cards_dir

        insight_file = (
            Path(args.insight_file)
            if args.insight_file
            else v2_insight_cards_dir() / "sample_licensed_cards.yaml"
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
            s_rep = evaluate_shadow_run_acceptance_db(session, args.tenant, period=args.period)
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
        created_dt = (
            _parse_cli_date(args.created_date) or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        )
        pack = build_blind_ab_pack(args.pack_id, src_pairs, seed=args.seed, created_date=created_dt)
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
                erp_tag = "ERP现成可用" if "erp_ready" in s.status else "需补终端POS/菜单快照"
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
                    raw_cli_cfg = getattr(args, "config_dir", None)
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
                        config_dir=Path(raw_cli_cfg) if raw_cli_cfg is not None else None,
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
                    if not (args.baseline_start and args.baseline_end and args.start and args.end):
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
                f"  提案预检结果：{gt['promotion_status']}（当前生效版本={gt['active_version']}，"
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
                f"新增提案 {out['new_proposals_count']} 项，"
                f"其中待签认 {out['new_pending_count']} 项"
            )
            print(
                "未运行自动化回归套件。预测回测不能证明经营改善。"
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
            print(card["regression_disclosure"])
            for p in card["blocked_proposals"]:
                print(f"  - [{p['proposal_id']}] 暂停签认，{p['approval_issue']}")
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
        elif res["proposal_kind"] == "new_tool_incubation":
            print(f"已确认孵化材料 {res['proposal_id']}，尚未启用新工具或策略。")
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
                with rls_session(args.tenant, args.user, args.role, engine=app_engine()) as session:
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
            print(f"  已淘汰/暂缓防呆项：{len(prop_reg.rejected_or_deferred_guardrails)} 条")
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
            rb_pack, backtest_report=bt_bridge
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
            print(
                f"  提案预检：{gate_preview.promotion_status}，"
                "未运行自动化回归套件，经营改善未验证"
            )
        return 0

    if cmd == "gtin-catalog":
        from shangmao.ontology.gtin_catalog import (
            inspect_gtin_catalog,
            lookup_gtin,
            search_gtin_catalog,
        )

        raw_cfg_arg = getattr(args, "config_dir", None)
        eff_folder = Path(raw_cfg_arg) if raw_cfg_arg else folder
        explicit_cat = Path(args.catalog_path) if args.catalog_path else None
        if args.gtin:
            res = lookup_gtin(args.gtin, eff_folder, catalog_path=explicit_cat).to_dict()
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif res["status"] == "matched" and res["record"]:
                rec = res["record"]
                print(
                    f"MATCH {rec['gtin']}: {rec['canonical_name']} | "
                    f"品牌={rec['brand'] or '-'} | 类目={rec['standard_category']} | "
                    f"层级={rec['pack_level']}"
                )
            elif res["status"] == "conflict" and res["conflict"]:
                cf = res["conflict"]
                print(
                    f"CONFLICT {cf['gtin']}: {cf['conflict_type']} "
                    f"(候选 {cf['candidate_count']} 项，主品名={cf['dominant_name']})"
                )
            else:
                print(
                    f"{str(res['status']).upper()} {res['gtin']}"
                    + (f" ({res['fallback_reason']})" if res.get("fallback_reason") else "")
                )
            return 0

        if args.search:
            sres = search_gtin_catalog(
                args.search,
                limit=args.limit,
                config_dir=eff_folder,
                catalog_path=explicit_cat,
            )
            if args.json:
                print(json.dumps(sres, ensure_ascii=False, indent=2))
            else:
                items = sres.get("items") or []
                print(f"检索 {args.search!r}: 命中 {len(items)} 条")
                for item in items:
                    print(
                        f"  - {item['gtin']} | {item['canonical_name']} | "
                        f"{item['standard_category']} | {item['pack_level']}"
                    )
            return 0

        st = inspect_gtin_catalog(eff_folder, catalog_path=explicit_cat)
        if args.json:
            print(json.dumps(st.to_public_dict(), ensure_ascii=False, indent=2))
        elif st.installed:
            print(
                f"快消69码标品词典已就绪 ({st.schema_version}): "
                f"洁净标品 {st.master_count} 条 | SPU簇 {st.spu_cluster_count} 个 | "
                f"别名 {st.alias_count} 条 | 冲突隔离 {st.conflict_count} 条"
            )
        else:
            print(f"快消69码标品词典未挂载（原因：{st.fallback_reason}，已静默回退原样主数据）")
        return 0

    parser.exit(2, f"未知 v2 子命令: {cmd}\n")
    return 2
