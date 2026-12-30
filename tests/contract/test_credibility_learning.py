"""合成账验证经营回测、重算和审批。生产策略不在测试范围内。"""

from datetime import date, timedelta

import pytest
from sqlalchemy import text

from shangmao.diagnosis.flywheel_store import (
    approve_learning_proposal_db,
    build_boss_evolution_card_db,
    run_flywheel_learning_cycle_db,
)
from tests.contract.test_credibility import _coverage, _sale, _seed_sales_world
from tests.contract.test_credibility_profit import _store

pytestmark = pytest.mark.contract
CUT = date(2026, 11, 30)
END = date(2026, 12, 14)
HISTORY = (CUT - timedelta(days=180)).isoformat()
SKILL = "apparent_churn_hidden_blocker"


def _world(seed, *, first=HISTORY, last="2026-12-14", n=5):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        stores = [c] + [_store(s, t, i) for i in range(1, n)]
        for i, store in enumerate(stores):
            for age in (34, 24, 14):
                _sale(s, t, b, store, p, f"BEF-{i}-{age}", day=str(CUT - timedelta(days=age)))
        s.execute(
            text(
                "UPDATE sync_batches SET data_cutoff_at='2026-12-14T23:59:59+08'"
                " WHERE tenant_id=:t AND batch_id=:b"
            ),
            {"t": t, "b": b},
        )
        _coverage(s, t, b, start=first, end=last)
        s.commit()
    return b, stores, p


def _post(seed, w, day="2026-12-03"):
    b, stores, p = w
    with seed.session() as s:
        for i, c in enumerate(stores):
            _sale(s, seed.tenant_id, b, c, p, f"POST-{i}", day=day)
        s.commit()


def _cycle(s, t, role="boss", **kw):
    return run_flywheel_learning_cycle_db(s, t, role=role, as_of_date=END, **kw)


def _approve(s, t, pid):
    return approve_learning_proposal_db(
        s, t, pid, approved_by="boss", role="boss", decision_note="合成验证"
    )


def _thresh(d):
    return [p for p in d if p["proposal_kind"] == "threshold_tuning"]


def _card(s, t):
    return build_boss_evolution_card_db(s, t, role="boss")


@pytest.mark.parametrize(
    ("first", "last"),
    [
        ("2026-10-01", "2026-11-30"),
        (HISTORY, "2026-11-30"),
        (HISTORY, "2026-12-13"),
        ("2026-06-05", "2026-12-14"),
    ],
)
def test_absence_is_not_churn(seed, as_role, first, last):
    t = seed.tenant_id
    _world(seed, first=first, last=last)
    with as_role(t, "boss", "boss") as s:
        result = _cycle(s, t)
        row = result["backtest_runs"][0]
        assert row["gate_status"] == "insufficient_data", (
            row["evaluated_stores"],
            row["winner_multiplier"],
            row.get("winner_score"),
        )
        assert row["evaluated_stores"] == 0
        assert row["excluded_stores"] == 5
        assert row["scoreboard"] == []
        assert not _thresh(result["new_proposals"])
        assert not _thresh(_card(s, t)["pending_proposals"])


@pytest.mark.parametrize("rerun", [False, True])
def test_correction_cannot_approve_old_winner(seed, as_role, rerun):
    t = seed.tenant_id
    w = _world(seed)
    with as_role(t, "boss", "boss") as s:
        r = _cycle(s, t)
        old = r["backtest_runs"][0]
        assert old["gate_status"] == "passed"
        assert old["winner_multiplier"] == "1.3"
        pid = _thresh(r["new_proposals"])[0]["proposal_id"]
    _post(seed, w)
    with as_role(t, "boss", "boss") as s:
        if rerun:
            new = _cycle(s, t)["backtest_runs"][0]
            assert new["gate_status"] == "failed"
            assert new["winner_multiplier"] is None
            actual = s.execute(
                text(
                    "SELECT run_id,gate_status FROM diag_backtest_runs"
                    " WHERE tenant_id=:t ORDER BY id"
                ),
                {"t": t},
            ).all()
            assert actual == [(old["run_id"], "passed"), (new["run_id"], "failed")], actual
            assert new["run_id"] != old["run_id"]
        with pytest.raises(ValueError, match=r"回测|失效"):
            _approve(s, t, pid)
        card = _card(s, t)
        assert card["active_policies"] == []
        assert not _thresh(card["pending_proposals"])


def test_parameter_bounds_are_not_regression(seed, as_role):
    t = seed.tenant_id
    _world(seed)
    with as_role(t, "boss", "boss") as s:
        _cycle(s, t)
        p = _thresh(_card(s, t)["pending_proposals"])[0]
        g = p["gate_results"]
        assert "gate_2_regression_zero_break" not in g, g
        assert g["gate_2_param_bounds_and_recall_guard"] is True
        assert g["regression_status"] == "not_run"
        assert g.get("gate_regression_ok") is None


def _feedback_history(seed, *, verified=True, n=5, improved=False):
    t = seed.tenant_id
    with seed.session() as s:
        for i in range(n):
            day = date(2026, 9, 1) + timedelta(days=i * 8)
            args = {
                "t": t,
                "snap": f"S-{i}",
                "f": f"F-{i}",
                "skill": SKILL,
                "day": day,
                "end": day + timedelta(days=7),
                "decision": "reclassified" if verified else "adopted",
                "truth": "stock_out" if verified else "",
                "outcome": "improved" if improved else "no_change",
            }
            s.execute(
                text("""INSERT INTO diag_snapshots
              (tenant_id,snapshot_id,skill_id,skill_version,case_id,store_canonical_key,observation_date,fault_stage,
               recommended_action,judgment_status,evidence_fingerprint,data_authenticity)
              VALUES(:t,:snap,:skill,'1.0.0',:snap,:snap,:day,'ar_lock','collect','actionable',repeat('a',64),'simulated')"""),
                args,
            )
            s.execute(
                text("""INSERT INTO diag_feedbacks
               (tenant_id,feedback_id,snapshot_id,actor_id,actor_role,feedback_date,
                decision,actual_fault_stage,actual_reason,outcome_status,outcome_date,outcome_horizon_days,outcome_evidence_ref)
               VALUES(:t,:f,:snap,'ops','ops',:day,:decision,:truth,'合成复核',:outcome,:end,7,:f)"""),
                args,
            )
        s.commit()


@pytest.mark.parametrize("verified", [False, True])
def test_feedback_stage_and_effect_need_independent_truth(seed, as_role, verified):
    t = seed.tenant_id
    _feedback_history(seed, verified=verified)
    with as_role(t, "boss", "boss") as s:
        r = _cycle(s, t)
        row = next(x for x in r["backtest_runs"] if x["run_id"].startswith("BT-FB-"))
        if not verified:
            assert row["sample_count"] == 0, row["baseline_metrics"]
            assert row["gate_status"] == "insufficient_data"
        else:
            assert row["candidate_metrics"]["fault_precision"] == "0.8000"
            assert row["candidate_metrics"]["action_effectiveness"] is None, row[
                "candidate_metrics"
            ]
            assert row["action_comparison"] == "not_comparable"


@pytest.mark.parametrize(
    ("post", "repurchased"),
    [(None, 0), ("2026-12-01", 5), ("2026-12-14", 5), ("2026-12-15", 0)],
)
def test_observed_labels_and_boundary(seed, as_role, post, repurchased):
    t = seed.tenant_id
    world = _world(seed)
    if post:
        _post(seed, world, post)
    with as_role(t, "ops", "ops") as s:
        r = _cycle(s, t, role="ops")
        a = r["backtest_runs"][0]
        assert a["windows"]["covered"]
        assert a["windows"]["outcome_start"] == "2026-12-01"
        assert a["windows"]["outcome_end"] == str(END)
        assert a["evaluated_stores"] == 5
        assert a["excluded_stores"] == 0
        assert a["stalled_stores"] == 5 - repurchased
        assert a["repurchased_stores"] == repurchased
        assert a["baseline_score"]["fn"] == 5 - repurchased
        assert a["baseline_score"]["tn"] == repurchased
        if repurchased:
            assert a["gate_status"] == "failed"
            assert a["winner_multiplier"] is None
            assert not _thresh(r["new_proposals"])
        else:
            assert a["gate_status"] == "passed"
            assert a["winner_score"]["tp"] == 5
            assert a["winner_score"]["f1"] == "1.0000"
            assert a["winner_multiplier"] == "1.3"


@pytest.mark.parametrize("domain", ["sales_lines", "returns"])
@pytest.mark.parametrize("day", ["2026-11-30", "2026-12-01", "2026-12-10", "2026-12-14"])
def test_one_missing_day_has_no_label(seed, as_role, domain, day):
    t = seed.tenant_id
    b, _, _ = _world(seed)
    with seed.session() as s:
        s.execute(
            text("""INSERT INTO sync_batch_coverage
            (tenant_id,batch_id,domain,business_date,status,reason)
            VALUES(:t,:b,:domain,:day,'unknown','合成补传待核')"""),
            {"t": t, "b": b, "day": day, "domain": domain},
        )
        s.commit()
    with as_role(t, "ops", "ops") as s:
        r = _cycle(s, t, role="ops")["backtest_runs"][0]
        assert r["gate_status"] == "insufficient_data"
        assert r["evaluated_stores"] == 0
        assert r["exclusions"]["incomplete_window"] == 5
        assert r["stalled_stores"] == r["repurchased_stores"] == 0
        key = "history_issues" if day <= str(CUT) else "outcome_issues"
        assert any(day in issue and domain in issue for issue in r["windows"][key])


@pytest.mark.parametrize(
    "cause", ["min_stores", "late_export", "different_exporter", "short_history"]
)
def test_scope_evidence_and_minimum(seed, as_role, cause):
    t = seed.tenant_id
    b, stores, p = _world(seed, n=3 if cause == "min_stores" else 5)
    with seed.session() as s:
        if cause == "late_export":
            s.execute(
                text("UPDATE sync_batches SET data_cutoff_at='2026-12-13' WHERE batch_id=:b"),
                {"b": b},
            )
        if cause == "different_exporter":
            other = s.scalar(
                text("""INSERT INTO sync_batches
                (tenant_id,data_cutoff_at,exporter_name,batch_hash)
                VALUES(:t,'2026-12-15','other','other-syn') RETURNING batch_id"""),
                {"t": t},
            )
            s.execute(
                text("""UPDATE sync_batch_coverage SET batch_id=:other
               WHERE batch_id=:b AND business_date='2026-12-04'"""),
                {"b": b, "other": other},
            )
        if cause == "short_history":
            _sale(s, t, b, _store(s, t, 100), p, "ONE")
        s.commit()
    with as_role(t, "boss", "boss") as s:
        r = _cycle(s, t)["backtest_runs"][0]
        if cause == "min_stores":
            assert r["gate_status"] == "insufficient_data"
            assert r["evaluated_stores"] == 3
            assert r["excluded_stores"] == 0
        elif cause == "short_history":
            assert r["evaluated_stores"] == len(stores) == 5
            assert r["gate_status"] == "passed"
            assert r["exclusions"]["fewer_than_three_sale_dates"] == 1
        else:
            assert r["windows"]["exclusion_reasons"]
            assert r["excluded_stores"] == 5
            assert r["gate_status"] == "insufficient_data"
            assert not r["scoreboard"]


def _declare(seed, b, status):
    with seed.session() as s:
        s.execute(
            text("""INSERT INTO sync_batch_coverage
          (tenant_id,batch_id,domain,business_date,status,reason)
          VALUES (:t,:b,'returns','2026-12-12',:status,'合成替代声明')"""),
            {"t": seed.tenant_id, "b": b, "status": status},
        )
        s.commit()


@pytest.mark.parametrize("role", ["boss", "admin", "ops", "finance"])
def test_pending_has_one_head_per_evidence_chain(seed, as_role, role):
    t = seed.tenant_id
    b, _, _ = _world(seed)
    heads = []
    for i, status in enumerate(["passed", "insufficient_data", "passed", "passed"]):
        if i:
            _declare(seed, b, "unknown" if i == 1 else "complete")
        with as_role(t, role, role) as s:
            r = _cycle(s, t, role, triggered_by="scheduler")
            hit = r["backtest_runs"][0]
            assert hit["gate_status"] == status
            assert hit["supersedes_run_id"] == (heads[-1] if heads else None)
            heads.append(hit["run_id"])
            assert _cycle(s, t, role)["new_proposals_count"] == 0
            card = build_boss_evolution_card_db(s, t, role=role)
            assert len(card["pending_proposals"]) == int(status == "passed")
            assert card["blocked_count"] == (0, 1, 1, 2)[i]
            trail = card["recent_backtest_runs"]
            assert [v["run_id"] for v in trail] == list(reversed(heads))
            assert [v["is_latest_version"] for v in trail] == [True] + [False] * i
            if i == 0:
                pid = card["pending_proposals"][0]["proposal_id"]
            elif status == "passed":
                assert card["pending_proposals"][0]["proposal_id"] != pid
        if i:
            with as_role(t, "boss", "boss") as s, pytest.raises(ValueError, match=r"回测|失效"):
                _approve(s, t, pid)
    assert len(set(heads)) == 4
    with as_role(t, "boss", "boss") as s:
        assert s.scalar(text("SELECT count(*) FROM diag_backtest_runs")) == 4
        assert s.scalar(text("SELECT count(*) FROM diag_learning_proposals")) == 3
        rows = _card(s, t)["pending_proposals"]
        assert len(rows) == 1
        assert rows[0]["backtest_run_id"] == heads[-1]
        assert _approve(s, t, rows[0]["proposal_id"])["active_version"] == "1.1.0"
        assert _card(s, t)["pending_proposals"] == []
        assert _card(s, t)["active_policies"][0]["params"]["overdue_gap_multiplier"] == "1.3"


@pytest.mark.parametrize("kind", ["threshold_tuning", "candidate_case_pack"])
@pytest.mark.parametrize(
    "change", ["proposal", "parameters", "baseline", "orphan", "status", "recount", "gate"]
)
def test_changed_proposal_or_source_blocks_before_write(seed, as_role, kind, change):
    t = seed.tenant_id
    if kind == "threshold_tuning":
        _world(seed)
    else:
        _feedback_history(seed)
    with as_role(t, "boss", "boss") as s:
        r = _cycle(s, t)
        pid = next(p["proposal_id"] for p in r["new_proposals"] if p["proposal_kind"] == kind)
        p = next(p for p in _card(s, t)["pending_proposals"] if p["proposal_id"] == pid)
        rid = p["backtest_run_id"]
        assert p["gate_results"]["regression_status"] == "not_run"
    with seed.session() as s:
        args = {"t": t, "rid": rid, "pid": pid}
        if change == "proposal":
            sql = """UPDATE diag_learning_proposals SET payload_json=jsonb_set(
                 payload_json,'{params,other}','1') WHERE proposal_id=:pid AND tenant_id=:t"""
        elif change == "parameters":
            sql = """UPDATE diag_backtest_runs SET candidate_params_json='{}'
                 WHERE run_id=:rid AND tenant_id=:t"""
        elif change == "baseline":
            sql = """UPDATE diag_backtest_runs SET baseline_version='9.0.0'
                 WHERE run_id=:rid AND tenant_id=:t"""
        elif change == "orphan":
            sql = """UPDATE diag_learning_proposals SET backtest_run_id=NULL
                 WHERE proposal_id=:pid AND tenant_id=:t"""
        elif change == "status":
            sql = """UPDATE diag_backtest_runs SET gate_status='failed'
                 WHERE run_id=:rid AND tenant_id=:t"""
        elif change == "recount":
            sql = """UPDATE diag_backtest_runs SET evaluated_count=99
                 WHERE run_id=:rid AND tenant_id=:t"""
        else:
            sql = """UPDATE diag_learning_proposals SET gate_results_json='{}'
                WHERE proposal_id=:pid AND tenant_id=:t"""
        s.execute(text(sql), args)
        s.commit()
    with as_role(t, "boss", "boss") as s:
        card = _card(s, t)
        assert not [p for p in card["pending_proposals"] if p["proposal_id"] == pid]
        assert any(
            p["proposal_id"] == pid and p["approval_issue"] for p in card["blocked_proposals"]
        )
        with pytest.raises(ValueError, match=r"门禁|失效|回测"):
            _approve(s, t, pid)
        assert not _card(s, t)["active_policies"]


@pytest.mark.parametrize("change", ["run", "approval"])
def test_failure_between_writes_is_atomic(seed, as_role, monkeypatch, change):
    from shangmao.diagnosis import flywheel_store as store

    t = seed.tenant_id
    b, _, _ = _world(seed)
    with as_role(t, "boss", "boss") as s:
        first = _cycle(s, t)
        pid = first["new_proposals"][0]["proposal_id"]

    def fail(*args, **kwargs):
        raise RuntimeError("合成中断")

    with as_role(t, "boss", "boss") as s:
        if change == "run":
            _declare(seed, b, "complete")
            monkeypatch.setattr(store, "_persist_learning_proposal", fail)
            with pytest.raises(RuntimeError, match="合成中断"):
                _cycle(s, t)
        else:
            execute = s.execute

            def interrupt(statement, *args, **kwargs):
                if "SET status = 'promoted_with_rollback_anchor'" in str(statement):
                    fail()
                return execute(statement, *args, **kwargs)

            monkeypatch.setattr(s, "execute", interrupt)
            with pytest.raises(RuntimeError, match="合成中断"):
                _approve(s, t, pid)
        assert s.scalar(text("SELECT COUNT(*) FROM diag_backtest_runs")) == 1
        assert s.scalar(text("SELECT COUNT(*) FROM diag_skill_policy_versions")) == 0
        assert (
            s.scalar(text("SELECT status FROM diag_learning_proposals"))
            == "pending_human_promotion"
        )
        assert len(_card(s, t)["pending_proposals"]) == int(change == "approval")


@pytest.mark.parametrize("first", ["approval", "recalculate", "duplicate"])
def test_two_connections_serialize_approval_and_recalculation(seed, as_role, first):
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue
    from time import monotonic, sleep

    t = seed.tenant_id
    w = _world(seed)
    with as_role(t, "ops", "ops") as s:
        result = _cycle(s, t, "ops")
        pid = result["new_proposals"][0]["proposal_id"]
    if first == "recalculate":
        _post(seed, w)
    waiters = Queue()

    def second():
        with as_role(t, "later", "boss") as other:
            waiters.put(other.scalar(text("SELECT pg_backend_pid()")))
            if first == "approval":
                return _cycle(other, t)["backtest_runs"][0]["baseline_version"]
            with pytest.raises(ValueError, match=r"失效|回测"):
                _approve(other, t, pid)
            return "blocked"

    with ThreadPoolExecutor(max_workers=1) as pool:
        with as_role(t, "first", "boss") as s:
            if first == "recalculate":
                assert _cycle(s, t)["backtest_runs"][0]["gate_status"] == "failed"
            else:
                assert _approve(s, t, pid)["active_version"] == "1.1.0"
            future = pool.submit(second)
            waiter = waiters.get(timeout=5)
            end = monotonic() + 5
            while not s.scalar(
                text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": waiter}
            ):
                assert monotonic() < end
                assert not future.done()
                sleep(0.01)
        assert future.result(timeout=5) == ("1.1.0" if first == "approval" else "blocked")
    with as_role(t, "boss", "boss") as s:
        card = _card(s, t)
        assert not card["pending_proposals"]
        assert len(card["active_policies"]) == int(first != "recalculate")


@pytest.mark.parametrize("kind", ["candidate_case_pack", "threshold_tuning"])
def test_legacy_no_version_can_be_read_but_not_promoted(seed, as_role, kind):
    from shangmao.diagnosis.flywheel_store import _persist_learning_proposal

    t = seed.tenant_id
    gates = (
        {
            "gate_1_time_split_backtest": True,
            "gate_2_regression_zero_break": True,
            "gate_3_safety_and_desensitized": True,
        }
        if kind == "threshold_tuning"
        else {
            "gate_backtest_ok": True,
            "gate_regression_ok": True,
            "gate_hygiene_ok": True,
            "gate_human_signoff_ok": False,
        }
    )
    with as_role(t, "boss", "boss") as s:
        _persist_learning_proposal(
            s,
            t,
            proposal_id="OLD-PROPOSAL",
            proposal_kind=kind,
            skill_id=SKILL,
            source_version="1.0.0",
            target_version="1.1.0",
            title="历史材料",
            plain_summary="旧口径",
            backtest_run_id=None,
            payload={"params": {}},
            gate_results=gates,
            status="pending_human_promotion",
        )
        card = _card(s, t)
        assert card["pending_proposals"] == []
        old = card["blocked_proposals"][0]
        assert old["recorded_status"] == "pending_human_promotion"
        assert old["gate_results"]["regression_status"] == "legacy_unverified"
        assert old["gate_results"]["gate_regression_ok"] is None
        with pytest.raises(ValueError, match="历史提案缺少关联回测版本"):
            _approve(s, t, "OLD-PROPOSAL")
        assert not _card(s, t)["active_policies"]
        assert s.scalar(text("SELECT gate_results_json FROM diag_learning_proposals")) == gates


def test_verified_case_requires_live_feedback_and_manual_approval(seed, as_role):
    from shangmao.diagnosis.flywheel_store import rollback_skill_policy_db

    t = seed.tenant_id
    _feedback_history(seed)
    with as_role(t, "ops", "ops") as s:
        r = _cycle(s, t, "ops")
        pid = next(
            p["proposal_id"]
            for p in r["new_proposals"]
            if p["proposal_kind"] == "candidate_case_pack"
        )
        assert _cycle(s, t, "ops")["new_proposals_count"] == 0
    with as_role(t, "boss", "boss") as s:
        card = _card(s, t)
        # 高频新盲区同时触发一项独立的工具孵化，不能与改判回测合计。
        assert sorted(p["proposal_kind"] for p in card["pending_proposals"]) == [
            "candidate_case_pack",
            "new_tool_incubation",
        ]
        cases = [
            p for p in card["pending_proposals"] if p["proposal_kind"] == "candidate_case_pack"
        ]
        assert len(cases) == 1
        p = cases[0]
        assert p["proposal_id"] == pid
        assert not card["active_policies"]
        assert not p["auto_applied"]
        assert p["gate_results"]["gate_regression_ok"] is None
        assert p["gate_results"]["gate_human_signoff_ok"] is False
        assert "未运行自动化回归" in card["regression_disclosure"]
        assert _approve(s, t, pid)["rollback_to_version"] == "1.0.0"
        assert _card(s, t)["active_policies"][0]["params"]["candidate_case_count"] == 5
        gates = s.scalar(
            text("SELECT gate_results_json FROM diag_learning_proposals WHERE proposal_id=:pid"),
            {"pid": pid},
        )
        assert gates["gate_human_signoff_ok"]
        assert gates["gate_regression_ok"] is None
        assert (
            rollback_skill_policy_db(s, t, SKILL, actor_id="boss", role="boss")["restored_version"]
            == "1.0.0"
        )


def test_removed_case_evidence_invalidates_current_and_allows_new_chain(seed, as_role):
    t = seed.tenant_id
    _feedback_history(seed)
    with as_role(t, "boss", "boss") as s:
        r = _cycle(s, t)
        pid = next(
            p["proposal_id"]
            for p in r["new_proposals"]
            if p["proposal_kind"] == "candidate_case_pack"
        )
    with seed.session() as s:
        s.execute(
            text("""UPDATE diag_feedbacks SET outcome_status='pending',outcome_date=NULL,
            feedback_date='2026-12-14' WHERE tenant_id=:t"""),
            {"t": t},
        )
        s.commit()
    with as_role(t, "boss", "boss") as s:

        def assert_case_stopped():
            check = _card(s, t)
            assert [p["proposal_kind"] for p in check["pending_proposals"]] == [
                "new_tool_incubation"
            ]
            assert not any(p["proposal_id"] == pid for p in check["pending_proposals"])
            assert any(p["proposal_id"] == pid for p in check["blocked_proposals"])
            assert not check["active_policies"]

        assert_case_stopped()
        with pytest.raises(ValueError, match="失效"):
            _approve(s, t, pid)
        next_report = _cycle(s, t)["backtest_runs"]
        assert next_report[-1]["gate_status"] == "insufficient_data"
        assert next_report[-1]["supersedes_run_id"] == r["backtest_runs"][-1]["run_id"]
        assert_case_stopped()


@pytest.mark.parametrize("corrected", [False, True])
def test_approval_api_replays_current_outcome(seed, tmp_path, monkeypatch, corrected):
    from shangmao.instance import init_instance
    from tests.contract.test_target_profit_api_contract import _basic, _client_for, _csrf_headers

    t = seed.tenant_id
    w = _world(seed)
    root = tmp_path / "app"
    init_instance(root)
    api = "/api/v2/diagnosis/"
    with _client_for(t, "ops", "ops", root, monkeypatch) as ops:
        body = {"as_of_date": str(END)}
        created = ops.post(api + "flywheel/run-cycle", headers=_csrf_headers("ops"), json=body)
        assert created.status_code == 200
        result = created.json()
        pid = result["new_proposals"][0]["proposal_id"]
        assert len(result["backtest_runs"]) == 1
        assert not result["auto_applied"]
        approval = f"{api}proposals/{pid}/approve"
        assert ops.post(approval, headers=_csrf_headers("ops"), json={}).status_code == 403
        again = ops.post(api + "flywheel/run-cycle", headers=_csrf_headers("ops"), json=body)
        assert again.status_code == 200
        assert again.json()["new_proposals_count"] == 0
        assert again.json()["backtest_runs"] == result["backtest_runs"]
    with _client_for(t, "boss", "boss", root, monkeypatch) as boss:

        def card():
            response = boss.get(api + "evolution-card", headers=_basic("boss"))
            assert response.status_code == 200
            return response.json()

        before = card()
        assert before["pending_proposals"][0]["proposal_id"] == pid
        assert "无独立回归" in before["regression_disclosure"]
        assert not before["active_policies"]
        if corrected:
            _post(seed, w)
            assert not card()["pending_proposals"]
            assert "失效" in card()["blocked_proposals"][0]["approval_issue"]
        answer = boss.post(
            approval, headers=_csrf_headers("boss"), json={"decision_note": "合成复验"}
        )
        if corrected:
            assert answer.status_code == 422
            assert "失效" in answer.json()["detail"]
            assert not card()["active_policies"]
            rerun = boss.post(api + "flywheel/run-cycle", headers=_csrf_headers("boss"), json=body)
            assert rerun.json()["backtest_runs"][0]["gate_status"] == "failed"
            assert not card()["pending_proposals"]
            assert card()["recent_backtest_runs"][0]["gate_status"] == "failed"
        else:
            assert answer.status_code == 200
            assert answer.json()["active_version"] == "1.1.0"
            assert card()["active_policies"][0]["params"] == {"overdue_gap_multiplier": "1.3"}
            undo = boss.post(
                f"{api}policies/{SKILL}/rollback",
                headers=_csrf_headers("boss"),
                json={"reason": "合成撤回"},
            )
            assert undo.status_code == 200
            assert undo.json()["restored_version"] == "1.0.0"
    with _client_for(t, "rep", "sales", root, monkeypatch) as rep:
        assert rep.get(api + "evolution-card", headers=_basic("rep")).status_code == 403
        assert rep.post(approval, headers=_csrf_headers("rep"), json={}).status_code == 403


@pytest.mark.parametrize("kind", ["candidate_case_pack", "threshold_tuning"])
def test_signed_decision_only_flagged_not_auto_reverted(seed, as_role, kind):
    t = seed.tenant_id
    b, _, _ = _world(seed)
    if kind == "candidate_case_pack":
        _feedback_history(seed)
    with as_role(t, "boss", "boss") as s:
        r = _cycle(s, t)
        item = next(p for p in r["new_proposals"] if p["proposal_kind"] == kind)
        pid = item["proposal_id"]
        _approve(s, t, pid)
        before = _card(s, t)["active_policies"][0]
        assert before["review_note"] is None
        assert before["backtest_run_id"] == item["backtest_run_id"]
    _declare(seed, b, "unknown")
    with as_role(t, "boss", "boss") as s:
        after = _card(s, t)["active_policies"][0]
        assert "需复核" in after["review_note"]
        assert {**after, "review_note": None} == before
        assert (
            s.scalar(
                text("SELECT status FROM diag_learning_proposals WHERE proposal_id=:p"), {"p": pid}
            )
            == "promoted_with_rollback_anchor"
        )


def test_complete_six_store_history_promotes_and_rolls_back(seed, as_role):
    """同样的两家自然波动、两家停购和两家正常复购，另造逐日完整的账。"""
    from shangmao.diagnosis.flywheel_store import (
        load_active_skill_policy_db,
        rollback_skill_policy_db,
    )

    t = seed.tenant_id
    cut = date(2026, 11, 16)
    end = cut + timedelta(days=14)
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        for i, age in enumerate([16, 17, 23, 25, 6, 6]):
            store = _store(s, t, i) if i else c
            for gap in (0, 10, 20, 30):
                day = cut - timedelta(days=age + gap)
                _sale(s, t, b, store, p, f"PRE-{i}-{gap}", day=str(day))
            if i in {0, 1, 4, 5}:
                _sale(s, t, b, store, p, f"POST-{i}", day=str(cut + timedelta(days=i + 4)))
        s.execute(
            text(
                "UPDATE sync_batches SET data_cutoff_at='2026-11-30T23:59:59+08' "
                "WHERE tenant_id=:t AND batch_id=:b"
            ),
            {"t": t, "b": b},
        )
        _coverage(s, t, b, start=str(cut - timedelta(days=180)), end=str(end))
        s.commit()
    with as_role(t, "ops", "ops") as s:
        result = run_flywheel_learning_cycle_db(s, t, role="ops", as_of_date=end)
        race = result["backtest_runs"][0]
        assert race["evaluated_stores"] == 6
        assert race["excluded_stores"] == 0
        assert (race["stalled_stores"], race["repurchased_stores"]) == (2, 4)
        assert race["winner_multiplier"] == "1.8"
        for score, fp, f1 in [
            (race["baseline_score"], 2, "0.6667"),
            (race["winner_score"], 0, "1.0000"),
        ]:
            assert (score["tp"], score["fp"], score["fn"], score["tn"]) == (2, fp, 0, 4 - fp)
            assert score["f1"] == f1
        assert not result["auto_applied"]
        pid = _thresh(result["new_proposals"])[0]["proposal_id"]
    with as_role(t, "boss", "boss") as s:
        assert load_active_skill_policy_db(s, t, SKILL).version == "1.0.0"
        assert _approve(s, t, pid)["active_version"] == "1.1.0"
        assert load_active_skill_policy_db(s, t, SKILL).params["overdue_gap_multiplier"] == "1.8"
        undo = rollback_skill_policy_db(
            s, t, SKILL, actor_id="boss", role="boss", reason="交叉核对"
        )
        assert undo["restored_version"] == "1.0.0"
        assert load_active_skill_policy_db(s, t, SKILL).version == "1.0.0"


@pytest.mark.parametrize("second_kind", ["threshold_tuning", "candidate_case_pack"])
def test_new_evidence_after_rollback_keeps_earlier_decision(seed, as_role, second_kind):
    from shangmao.diagnosis.flywheel_store import rollback_skill_policy_db

    t = seed.tenant_id
    batch, *_ = _world(seed)
    with as_role(t, "boss", "boss") as s:
        first = _thresh(_cycle(s, t)["new_proposals"])[0]
        approved = _approve(s, t, first["proposal_id"])
        assert approved["active_version"] == "1.1.0"
        rollback_skill_policy_db(s, t, SKILL, actor_id="boss", role="boss")
        saved = s.execute(
            text("""SELECT version, params_json, promoted_from_proposal_id,
                      approved_by,approved_at FROM diag_skill_policy_versions
                      WHERE tenant_id=:t AND skill_id=:sid AND version='1.1.0'"""),
            {"t": t, "sid": SKILL},
        ).one()
    _declare(seed, batch, "complete")
    if second_kind == "candidate_case_pack":
        _feedback_history(seed)
    with as_role(t, "boss", "boss") as s:
        r = _cycle(s, t)
        new = next(p for p in r["new_proposals"] if p["proposal_kind"] == second_kind)
        assert new["proposal_id"] != first["proposal_id"]
        second = _approve(s, t, new["proposal_id"])
        rows = s.execute(
            text("""SELECT version, params_json, promoted_from_proposal_id,
                      approved_by,approved_at FROM diag_skill_policy_versions
                      WHERE tenant_id=:t AND skill_id=:sid ORDER BY id"""),
            {"t": t, "sid": SKILL},
        ).all()
        assert [row.version for row in rows] == ["1.0.0", "1.1.0", "1.2.0"]
        assert rows[1] == saved
        assert rows[2].promoted_from_proposal_id == new["proposal_id"]
        assert second["active_version"] == "1.2.0"
        assert second["rollback_to_version"] == "1.0.0"
        assert (
            rollback_skill_policy_db(s, t, SKILL, actor_id="boss", role="boss")["restored_version"]
            == "1.0.0"
        )


@pytest.mark.parametrize("withdrawn", [True, False])
def test_incubation_material_requires_live_feedback_and_never_enables_policy(
    seed, as_role, withdrawn
):
    t = seed.tenant_id
    _feedback_history(seed)
    with as_role(t, "ops", "ops") as s:
        result = _cycle(s, t, "ops")
        pid = next(
            p["proposal_id"]
            for p in result["new_proposals"]
            if p["proposal_kind"] == "new_tool_incubation"
        )
        assert _cycle(s, t, "ops")["new_proposals_count"] == 0
    if withdrawn:
        with seed.session() as s:
            s.execute(
                text("""UPDATE diag_feedbacks SET decision='dismissed',
                actual_fault_stage='' WHERE tenant_id=:t
                AND feedback_id IN ('F-1','F-2','F-3')"""),
                {"t": t},
            )
            s.commit()
    with as_role(t, "boss", "boss") as s:
        if withdrawn:
            assert not any(p["proposal_id"] == pid for p in _card(s, t)["pending_proposals"])
            assert any(p["proposal_id"] == pid for p in _card(s, t)["blocked_proposals"])
            with pytest.raises(ValueError, match="孵化"):
                _approve(s, t, pid)
        else:
            res = _approve(s, t, pid)
            assert res["active_version"] is None
            assert res["rollback_to_version"] is None
            assert res["policy_activated"] is False
        assert not _card(s, t)["active_policies"]


@pytest.mark.parametrize("improved", [False, True])
def test_feedback_only_observes_the_adopted_side(seed, as_role, improved):
    """改进凭证属于已采纳动作，不能拿去给未执行的候选方案计分。"""
    t = seed.tenant_id
    _feedback_history(seed, verified=False, improved=improved)
    with as_role(t, "finance", "finance") as s:
        r = _cycle(s, t, "finance")
        row = next(x for x in r["backtest_runs"] if x["run_id"].startswith("BT-FB-"))
        assert row["unknown_truth_count"] == 5
        assert row["sample_count"] == 0
        assert row["gate_status"] == "insufficient_data"
        for side, expected in [("baseline_metrics", 5), ("candidate_metrics", 0)]:
            m = row[side]
            assert m["acted_count"] == m["observed_outcome_count"] == expected
            assert m["improved_count"] == expected * int(improved)
            assert m["effect_denominator"] == 0
            assert m["action_effectiveness"] is None
        assert not _card(s, t)["pending_proposals"]
