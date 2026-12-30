"""WO-54 Wave 1 认证安全、RLS 隔离、零外传总闸与跨波次共享底座回归测试。

覆盖：0039 迁移升级/降级/复升、改密吊销 PAT、反代头抢注拦截、/d 反向退货净额、
零外传拦截 updater 与外网探测、std_customers/std_assignments 片区分片 RLS + 连锁总部
订单 JOIN、CF-Connecting-IP 伪造防护、非法端口受控 422、安全带披露清洗、今日要办共享
脱敏、行动客户绑定与时间锚点、fin_fee_ledger 净价双计约束及成本/租户锁共享底座。
"""

from __future__ import annotations

import base64
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shangmao.actions.loop import create_action_from_signal, upsert_signal_event
from shangmao.api.app import create_app
from shangmao.api.updater_routes import _translate_updater_error
from shangmao.auth.api_tokens import create_personal_api_token, lookup_api_token
from shangmao.auth.network_info import check_remote_https_connectivity
from shangmao.auth.rate_limit import resolve_client_ip
from shangmao.auth.service import change_own_password, create_user_account
from shangmao.reconcile.cost_evidence import (
    SNAPSHOT_COST_MISSING_SQL,
    SNAPSHOT_INV_VAL_SQL,
    snapshot_effective_unit_cost_sql,
)
from shangmao.reconcile.safety_floor import SafetyFloorAlert, SafetyFloorReport
from shangmao.security.egress import (
    is_zero_egress_locked,
    strip_invisible_and_ctrl,
)
from shangmao.security.signed_link import sign_detail_link
from shangmao.updater.http_fetch import (
    RemoteFetchError,
    UnsafeSourceUrlError,
    _validate_proxy_url,
    safe_https_fetch_bytes,
    validate_https_source_url,
)
from shangmao.updater.pack_schema import PackValidationError
from shangmao.v2_config.compiler import ConfigCandidate, compile_config, write_lock_file
from shangmao.v2_runtime import (
    SALES_SAFE_TODO_DETAIL,
    resolve_tenant_v2_runtime,
    sanitize_safety_floor_for_role,
    sanitize_today_actions_for_non_finance,
)

pytestmark = pytest.mark.contract
_REPO_ROOT = Path(__file__).resolve().parents[2]
_CSRF = {"X-SMB-CSRF": "1"}
_LOCAL_PW = "Wo54LocalPass2026!"


def _write_lock(out_dir: Path, tenant_id: str, *, cloud: bool = False) -> Path:
    mode = "local_db_masked_domestic_api" if cloud else "pure_on_premise_template_only"
    compiled = compile_config(
        tenant_id,
        [
            ConfigCandidate(
                key="security.deployment_mode",
                value=mode,
                layer="L1_security_and_safety_floor",
                source="test",
                signoff_owner="owner_boss",
                evidence_ref="WO54-EV-001",
            )
        ],
        available_evidence_refs=frozenset({"WO54-EV-001"}),
        allowed_signoff_owners=frozenset({"owner_boss"}),
        as_of_date=date(2026, 11, 20),
    )
    return write_lock_file(compiled, out_dir)


def _pg_state(admin_engine) -> dict[str, object]:
    with admin_engine.connect() as conn:
        fn_pw = str(
            conn.scalar(
                text(
                    "SELECT pg_get_functiondef("
                    "'public.fn_auth_change_own_password(bigint,text,text)'::regprocedure)"
                )
            )
        )
        fn_verify = str(
            conn.scalar(
                text(
                    "SELECT pg_get_functiondef("
                    "'public.fn_verify_action_evidence_in_db("
                    "text,bigint,text,bigint,jsonb,text)'::regprocedure)"
                )
            )
        )
        policies = set(
            conn.scalars(
                text(
                    "SELECT policyname FROM pg_policies"
                    " WHERE schemaname = 'public'"
                    " AND tablename IN ('std_customers', 'std_assignments')"
                )
            ).all()
        )
        assign_qual = str(
            conn.scalar(
                text(
                    "SELECT qual FROM pg_policies"
                    " WHERE schemaname = 'public' AND tablename = 'std_assignments'"
                    " AND policyname = 'rls_std_assignments_sales_source'"
                )
            )
            or ""
        )
        dim_fn = conn.scalar(
            text(
                "SELECT to_regprocedure("
                "'public.fn_sales_visible_customer_dim_ids()') IS NOT NULL"
            )
        )
        constraint = conn.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_constraint"
                " WHERE conname = 'ck_fin_fee_ledger_no_subsidy_double_count')"
            )
        )
    return {
        "pw": fn_pw,
        "verify": fn_verify,
        "policies": policies,
        "assign_qual": assign_qual,
        "dim_fn": bool(dim_fn),
        "constraint": bool(constraint),
    }


def test_0039_migration_upgrade_downgrade_reeupgrade(admin_engine) -> None:
    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_REPO_ROOT / "migrations"))

    before = _pg_state(admin_engine)
    assert "sys_api_tokens" in str(before["pw"])
    assert "earlier than action/signal creation date" in str(before["verify"])
    assert "GREATEST(v_ver_dt - 30, v_today - 30)" in str(before["verify"])
    assert "rls_std_customers_sales_dim" in before["policies"]
    assert "rep_user_id" in str(before["assign_qual"])
    assert before["dim_fn"] is True
    assert before["constraint"] is True

    try:
        command.downgrade(cfg, "0038_audit_remediation")
        down = _pg_state(admin_engine)
        assert "sys_api_tokens" not in str(down["pw"])
        assert "earlier than action/signal creation date" not in str(down["verify"])
        assert "rls_std_customers_sales_dim" not in down["policies"]
        assert "rep_user_id" not in str(down["assign_qual"])
        assert down["dim_fn"] is False
        assert down["constraint"] is False
    finally:
        command.upgrade(cfg, "head")

    after = _pg_state(admin_engine)
    assert "sys_api_tokens" in str(after["pw"])
    assert "earlier than action/signal creation date" in str(after["verify"])
    assert "rls_std_customers_sales_dim" in after["policies"]
    assert "rep_user_id" in str(after["assign_qual"])
    assert after["dim_fn"] is True
    assert after["constraint"] is True


def test_change_own_password_revokes_all_active_api_tokens(admin_engine) -> None:
    t = "t-wo54-pw"
    with Session(admin_engine) as s, s.begin():
        alice = create_user_account(
            s,
            tenant_id=t,
            username="alice_wo54",
            display_name="改密甲",
            role="boss",
            password="OldPassWord2026!",
        )
        bob = create_user_account(
            s,
            tenant_id=t,
            username="bob_wo54",
            display_name="改密乙",
            role="finance",
            password="OtherPass2026!",
        )
    _, raw_alice, _ = create_personal_api_token(
        tenant_id=t, user_pk=alice.user_pk, label="alice-pat", engine=admin_engine
    )
    _, raw_bob, _ = create_personal_api_token(
        tenant_id=t, user_pk=bob.user_pk, label="bob-pat", engine=admin_engine
    )
    assert lookup_api_token(raw_alice, touch=False, engine=admin_engine) is not None

    change_own_password(
        tenant_id=t,
        user_pk=alice.user_pk,
        username=alice.username,
        current_password="OldPassWord2026!",
        new_password="NewPassWord2026!",
        engine=admin_engine,
    )

    with admin_engine.connect() as conn:
        rows = dict(
            conn.execute(
                text(
                    "SELECT user_pk, revoked_reason FROM sys_api_tokens"
                    " WHERE tenant_id = :t AND revoked_at IS NOT NULL"
                ),
                {"t": t},
            ).all()
        )
        bob_revoked = conn.scalar(
            text(
                "SELECT COUNT(*) FROM sys_api_tokens"
                " WHERE tenant_id = :t AND user_pk = :pk AND revoked_at IS NOT NULL"
            ),
            {"t": t, "pk": bob.user_pk},
        )
    assert rows == {alice.user_pk: "password_changed"}
    assert int(bob_revoked or 0) == 0
    assert lookup_api_token(raw_alice, touch=False, engine=admin_engine) is None
    assert lookup_api_token(raw_bob, touch=False, engine=admin_engine) is not None


@pytest.mark.parametrize(
    "header_name",
    [
        "X-Forwarded-For",
        "X-Forwarded-Host",
        "X-Forwarded-Proto",
        "X-Real-IP",
        "CF-Connecting-IP",
        "Forwarded",
    ],
)
def test_setup_and_local_enter_reject_any_proxy_forward_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, header_name: str
) -> None:
    monkeypatch.delenv("SMB_ALLOW_REMOTE_SETUP", raising=False)
    app = create_app(config_dir=tmp_path, local_identity=("t-proxy", "boss-1", "boss"))
    client = TestClient(app, client=("127.0.0.1", 54321))
    r_setup = client.post(
        "/api/auth/setup",
        headers={**_CSRF, header_name: "127.0.0.1"},
        json={
            "tenant_id": "t-proxy",
            "username": "intruder",
            "display_name": "抢注者",
            "password": "IntruderPass2026!",
            "role": "boss",
        },
    )
    assert r_setup.status_code == 403
    r_enter = client.get("/local-enter", headers={header_name: "127.0.0.1"})
    assert r_enter.status_code == 403


def test_setup_remote_env_allows_and_loopback_local_enter_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shangmao.api import auth_routes

    monkeypatch.delenv("SMB_ALLOW_REMOTE_SETUP", raising=False)
    app = create_app(config_dir=tmp_path, local_identity=("t-proxy", "boss-1", "boss"))
    local_c = TestClient(app, client=("127.0.0.1", 54321))
    assert local_c.get("/local-enter").status_code == 200

    monkeypatch.setenv("SMB_ALLOW_REMOTE_SETUP", "1")

    def _deny(**_kwargs: object) -> object:
        raise auth_routes.AuthError("test-denied", status_code=422)

    monkeypatch.setattr(auth_routes, "bootstrap_initial_admin", _deny)
    r = TestClient(app, client=("127.0.0.1", 54321)).post(
        "/api/auth/setup",
        headers={**_CSRF, "X-Forwarded-For": "127.0.0.1"},
        json={
            "tenant_id": "t-proxy",
            "username": "allowed",
            "display_name": "允许远程",
            "password": "AllowedPass2026!",
            "role": "boss",
        },
    )
    assert r.status_code == 422


def test_detail_page_reversal_return_nets_zero_and_marks_reversal(
    admin_engine, seed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SMB_LINK_SECRET", "wo54-test-link-secret-000000000000000000")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _LOCAL_PW)
    t = seed.tenant_id
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name,"
                    " batch_hash) VALUES (:t, now(), 'wo54', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"wo54-{t}"},
            ).scalar_one()
        )
        cid = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '回单测试店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        pid = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-WO54', '测试品', '饮品') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        oid = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-WO54-1', '2026-11-18', now(), :cid, :cid,"
                    "  'confirmed', :b) RETURNING order_id"
                ),
                {"t": t, "cid": cid, "b": bid},
            ).scalar_one()
        )
        lid = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :oid, :pid, '箱', 5, 1000, '箱', 5) RETURNING line_id"
                ),
                {"t": t, "oid": oid, "pid": pid},
            ).scalar_one()
        )
        ret_orig = int(
            db.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  return_status, header_return_amount_cents, is_reversal, batch_id)"
                    " VALUES (:t, 'RT-WO54-1', '2026-11-19', now(), :cid,"
                    "  'confirmed', 1000, FALSE, :b) RETURNING return_id"
                ),
                {"t": t, "cid": cid, "b": bid},
            ).scalar_one()
        )
        ret_rev = int(
            db.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  return_status, header_return_amount_cents, is_reversal,"
                    "  original_doc_id, batch_id)"
                    " VALUES (:t, 'RT-WO54-REV', '2026-11-20', now(), :cid,"
                    "  'confirmed', 1000, TRUE, :orig, :b) RETURNING return_id"
                ),
                {"t": t, "cid": cid, "orig": ret_orig, "b": bid},
            ).scalar_one()
        )
        for rid in (ret_orig, ret_rev):
            db.execute(
                text(
                    "INSERT INTO std_return_lines"
                    " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty,"
                    "  source_order_id, source_line_id)"
                    " VALUES (:t, :rid, :pid, '箱', 1, 1000, '箱', 1, :oid, :lid)"
                ),
                {"t": t, "rid": rid, "pid": pid, "oid": oid, "lid": lid},
            )
        db.commit()

    app = create_app(config_dir=tmp_path, local_identity=(t, "boss-1", "boss"))
    client = TestClient(app)
    order_link = sign_detail_link("/d", "sales_order:SO-WO54-1")
    r_order = client.get(order_link, auth=("boss-1", _LOCAL_PW))
    assert r_order.status_code == 200, r_order.text
    order_detail = r_order.json()["detail"]
    assert order_detail["returns_cents"] == 0
    assert order_detail["net_amount_cents"] == order_detail["amount_cents"]

    r_rev = client.get(
        sign_detail_link("/d", "return:RT-WO54-REV"), auth=("boss-1", _LOCAL_PW)
    )
    assert r_rev.status_code == 200, r_rev.text
    rev_detail = r_rev.json()["detail"]
    assert rev_detail["is_reversal"] is True
    assert "红冲" in rev_detail["amount_label"] or "反向" in rev_detail["amount_label"]

    r_orig = client.get(
        sign_detail_link("/d", "return:RT-WO54-1"), auth=("boss-1", _LOCAL_PW)
    )
    assert r_orig.status_code == 200
    orig_detail = r_orig.json()["detail"]
    assert orig_detail["is_reversal"] is False
    assert "红冲" not in orig_detail["amount_label"]


def test_zero_egress_blocks_updater_http_network_probe_and_keeps_local_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _LOCAL_PW)
    monkeypatch.delenv("SMB_TRUSTED_PROXY_CIDRS", raising=False)

    def _boom(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected network call: {request.url}")

    transport_client = httpx.Client(transport=httpx.MockTransport(_boom))
    with pytest.raises(RemoteFetchError, match="SMB_ZERO_EGRESS"):
        safe_https_fetch_bytes(
            "https://example.com/releases-manifest.json",
            max_bytes=1024,
            http_client=transport_client,
        )
    probe = check_remote_https_connectivity(
        "https://example.com", tenant_id="t-egress", config_dir=tmp_path
    )
    assert probe["ok"] is False
    assert "零外传" in probe["message"]

    app = create_app(
        config_dir=tmp_path,
        local_identity=("t-egress", "boss-1", "boss"),
        updater_http_client_factory=lambda: transport_client,
    )
    client = TestClient(app)
    headers = {**_CSRF, "Authorization": "Basic " + base64.b64encode(
        f"boss-1:{_LOCAL_PW}".encode()
    ).decode()}
    assert client.post(
        "/api/admin/updates/check", headers=headers, json={"source_id": "official"}
    ).status_code == 403
    assert client.post(
        "/api/admin/updates/packs/install",
        headers=headers,
        json={"source_id": "official", "pack_id": "demo-pack"},
    ).status_code == 403
    assert client.post(
        "/api/admin/remote-access/check",
        headers=headers,
        json={"public_base_url": "https://bot.example.com"},
    ).status_code == 403
    local = client.post(
        "/api/admin/updates/packs/install-local",
        headers=headers,
        json={
            "pack_b64": base64.b64encode(
                b"definitely-not-a-signed-pack-archive-payload-1234567890"
            ).decode()
        },
    )
    assert local.status_code == 400


def test_zero_egress_tenant_lock_direct_dir_and_updater_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _LOCAL_PW)
    tid = "t-direct-egress"
    _write_lock(tmp_path / tid, tid, cloud=False)
    assert is_zero_egress_locked(tid, tmp_path)[0] is True
    assert is_zero_egress_locked("t-no-lock-dir", tmp_path) == (False, "")
    (tmp_path / "t-no-lock-dir").mkdir()

    probe = check_remote_https_connectivity(
        "https://bot.example.com", tenant_id=tid, config_dir=tmp_path
    )
    assert probe["ok"] is False
    assert "零外传" in probe["message"]
    app = create_app(config_dir=tmp_path, local_identity=(tid, "boss-1", "boss"))
    headers = {**_CSRF, "Authorization": "Basic " + base64.b64encode(
        f"boss-1:{_LOCAL_PW}".encode()
    ).decode()}
    r = TestClient(app).post(
        "/api/admin/remote-access/check",
        headers=headers,
        json={"public_base_url": "https://bot.example.com"},
    )
    assert r.status_code == 403


def test_sales_customer_dim_rls_and_chain_hq_order_join(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name,"
                    " batch_hash) VALUES (:t, now(), 'wo54-rls', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"rls-{t}"},
            ).scalar_one()
        )
        hq = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '连锁总部', 'chain_hq') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        store_a = int(
            db.execute(
                text(
                    "INSERT INTO std_customers"
                    " (tenant_id, name, customer_role, parent_hq_id)"
                    " VALUES (:t, 'A线门店', 'terminal', :hq) RETURNING customer_id"
                ),
                {"t": t, "hq": hq},
            ).scalar_one()
        )
        store_b = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, 'B线门店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        other = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '未分配门店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        for cid, rep in ((store_a, "rep-a"), (store_b, "rep-b")):
            db.execute(
                text(
                    "INSERT INTO std_assignments"
                    " (tenant_id, customer_id, rep_user_id, valid_from,"
                    "  assignment_source, import_batch_id)"
                    " VALUES (:t, :cid, :rep, '2026-01-01', 'erp_master', :b)"
                ),
                {"t": t, "cid": cid, "rep": rep, "b": bid},
            )
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, order_status, batch_id)"
                " VALUES (:t, 'SO-CHAIN-1', '2026-11-18', now(), :hq, :store,"
                "  'confirmed', :b),"
                "        (:t, 'SO-B-1', '2026-11-18', now(), :b2, :b2, 'confirmed', :b)"
            ),
            {"t": t, "hq": hq, "store": store_a, "b2": store_b, "b": bid},
        )
        db.commit()

    assert other not in (hq, store_a, store_b)
    with as_role(t, "rep-a", "sales") as s:
        names = set(s.scalars(text("SELECT name FROM std_customers")).all())
        assert names == {"A线门店", "连锁总部"}
        reps = set(s.scalars(text("SELECT rep_user_id FROM std_assignments")).all())
        assert reps == {"rep-a"}
        docs = set(s.scalars(text("SELECT doc_no FROM std_sales_orders")).all())
        assert docs == {"SO-CHAIN-1"}
        joined = s.scalar(
            text(
                "SELECT c.name FROM std_sales_orders o"
                " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                " WHERE o.doc_no = 'SO-CHAIN-1'"
            )
        )
        assert joined == "连锁总部"
    with as_role(t, "rep-b", "sales") as s:
        assert set(s.scalars(text("SELECT name FROM std_customers")).all()) == {"B线门店"}
        assert set(s.scalars(text("SELECT rep_user_id FROM std_assignments")).all()) == {"rep-b"}
    with as_role(t, "boss-1", "boss") as s:
        assert len(s.scalars(text("SELECT rep_user_id FROM std_assignments")).all()) == 2
        assert set(s.scalars(text("SELECT name FROM std_customers")).all()) == {
            "连锁总部",
            "A线门店",
            "B线门店",
            "未分配门店",
        }


def test_cf_connecting_ip_requires_explicit_cloudflare_trust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SMB_TRUSTED_CLOUDFLARE_PROXY", raising=False)
    monkeypatch.setenv("SMB_TRUSTED_PROXY_CIDRS", "127.0.0.1/32")
    req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={
            "X-Forwarded-For": "198.51.100.7",
            "CF-Connecting-IP": "203.0.113.66",
        },
    )
    assert resolve_client_ip(req) == "198.51.100.7"  # type: ignore[arg-type]

    monkeypatch.setenv("SMB_TRUSTED_CLOUDFLARE_PROXY", "1")
    assert resolve_client_ip(req) == "203.0.113.66"  # type: ignore[arg-type]

    monkeypatch.setenv("SMB_TRUSTED_CLOUDFLARE_PROXY", "yes")
    untrusted = SimpleNamespace(
        client=SimpleNamespace(host="192.0.2.9"),
        headers={"X-Forwarded-For": "198.51.100.7", "CF-Connecting-IP": "203.0.113.66"},
    )
    assert resolve_client_ip(untrusted) == "192.0.2.9"  # type: ignore[arg-type]


def test_http_fetch_invalid_port_and_error_translation() -> None:
    with pytest.raises(UnsafeSourceUrlError):
        validate_https_source_url("https://example.com:notaport/x")
    with pytest.raises(UnsafeSourceUrlError):
        validate_https_source_url("https://example.com:70000/x")
    with pytest.raises(UnsafeSourceUrlError):
        _validate_proxy_url("http://proxy.example:bad")
    assert validate_https_source_url("https://example.com/path") == "https://example.com/path"
    assert _translate_updater_error(UnsafeSourceUrlError("bad")).status_code == 422
    assert _translate_updater_error(PackValidationError("bad")).status_code == 400


def test_safety_floor_disclosures_are_sanitized_for_ops_and_scm() -> None:
    report = SafetyFloorReport(
        as_of_date=date(2026, 11, 20),
        alerts=[
            SafetyFloorAlert(
                invariant_id="sf_01_ar_overdue_or_credit_breach",
                severity="critical",
                delivery_channel="finance_private",
                title="应收超限",
                detail="客户欠款 600000 cents",
                amount_cents=600000,
                billing_customer_id=12,
                evidence_docs=["SO-SECRET"],
                missing_data_disclosure=None,
            ),
            SafetyFloorAlert(
                invariant_id="sf_06_verified_cost_inversion_and_near_expiry",
                severity="critical",
                delivery_channel="finance_and_ops_private",
                title="成本倒挂",
                detail="订单 SO-SECRET 成本 200 cents < 售价 100 cents",
                amount_cents=100,
                billing_customer_id=None,
                evidence_docs=["SO-SECRET"],
                missing_data_disclosure=None,
            ),
        ],
        disclosures=[
            "sf_01 结算主体 12 关联应收 ¥6,000.00，按缺账期处理",
            "sf_02 收款单 PAY-SECRET-1 实收 ¥5,000.00、已核销 ¥4,000.00",
            "sf_04 退货单 RT-SECRET-1 单笔金额 ¥2,000.00 超线",
            "sf_06 SKU-X 缺成本 3 行，金额 400 cents",
            "本次无可评估经营数据（6 项安全带均返回 0 行），不视为平安",
        ],
    )
    ops = sanitize_safety_floor_for_role(report, "ops")
    ops_text = " ".join(ops.disclosures)
    for secret in (
        "6,000.00",
        "PAY-SECRET-1",
        "5,000.00",
        "RT-SECRET-1",
        "2,000.00",
        "400 cents",
        "应收余额",
    ):
        assert secret not in ops_text
    assert any("按岗位权限" in d for d in ops.disclosures)
    scm = sanitize_safety_floor_for_role(report, "scm")
    scm_text = " ".join(scm.disclosures)
    assert "PAY-SECRET-1" not in scm_text
    assert "6,000.00" not in scm_text
    assert sanitize_safety_floor_for_role(report, "boss") is report
    with pytest.raises(PermissionError):
        sanitize_safety_floor_for_role(report, "sales")


def test_sanitize_today_actions_shared_rule_for_sales_ops_and_finance() -> None:
    payload = {
        "items": [
            {
                "item_kind": "action",
                "signal_code": "S5",
                "title": "应收 ¥1000 门店回访",
                "detail": "门店应收余额 5000元 待核",
                "decision_title": "确认欠款 800元",
                "decision_detail": "冻结授信 3000元",
                "amount_cents": 123456,
                "unit_cost_cents": 999,
            },
            {
                "item_kind": "signal",
                "signal_code": "sf_06",
                "title": "成本倒挂",
                "detail": "单位成本 200 cents",
                "amount_cents": 400,
            },
        ],
        "disclosures": [],
    }
    sales = sanitize_today_actions_for_non_finance(payload, "sales")
    assert len(sales["items"]) == 1
    sales_item = sales["items"][0]
    assert "amount_cents" not in sales_item
    assert "unit_cost_cents" not in sales_item
    assert sales_item["detail"] == SALES_SAFE_TODO_DETAIL
    assert "1000" not in sales_item["title"]
    ops = sanitize_today_actions_for_non_finance(payload, "ops")
    assert len(ops["items"]) == 1
    assert "amount_cents" not in ops["items"][0]
    assert "5000" not in ops["items"][0]["detail"]
    assert ops["items"][0]["detail"] != payload["items"][0]["detail"]
    boss = sanitize_today_actions_for_non_finance(payload, "boss")
    assert boss is payload


def test_snapshot_effective_unit_cost_sql_semantics(admin_engine) -> None:
    assert SNAPSHOT_INV_VAL_SQL.startswith("(CASE")
    assert SNAPSHOT_COST_MISSING_SQL
    expr = snapshot_effective_unit_cost_sql()
    base_sql = (
        f"SELECT {expr} FROM"
        " (VALUES"
        "  ('missing', CAST(900 AS bigint), 2, CAST(500 AS bigint)),"
        "  ('conflict', CAST(900 AS bigint), 2, CAST(500 AS bigint)),"
        "  ('snapshot_unit', CAST(NULL AS bigint), 2, CAST(500 AS bigint)),"
        "  ('snapshot_total', CAST(1000 AS bigint), 4, CAST(NULL AS bigint)),"
        "  (CAST(NULL AS text), CAST(NULL AS bigint), 2, CAST(NULL AS bigint))"
        " ) s(cost_source, book_value_cents, on_hand, unit_cost_cents)"
        " CROSS JOIN (VALUES (CAST(300 AS bigint))) p(unit_cost_cents)"
    )
    with admin_engine.connect() as conn:
        vals = [
            None if row[0] is None else int(row[0])
            for row in conn.execute(text(base_sql)).all()
        ]
    assert vals == [None, None, 500, 250, 300]

    lot_expr = snapshot_effective_unit_cost_sql("s", "p", "lot")
    lot_sql = (
        f"SELECT {lot_expr} FROM"
        " (VALUES"
        "  ('snapshot_unit', CAST(NULL AS bigint), 2, CAST(500 AS bigint)),"
        "  ('missing', CAST(NULL AS bigint), 2, CAST(500 AS bigint)),"
        "  ('conflict', CAST(NULL AS bigint), 2, CAST(500 AS bigint))"
        " ) s(cost_source, book_value_cents, on_hand, unit_cost_cents)"
        " CROSS JOIN (VALUES (CAST(300 AS bigint))) p(unit_cost_cents)"
        " CROSS JOIN (VALUES (CAST(:lot AS bigint))) lot(unit_cost_cents)"
    )
    with admin_engine.connect() as conn:
        row_lot = conn.execute(text(lot_sql), {"lot": 777}).all()
        row_zero = conn.execute(text(lot_sql), {"lot": 0}).all()
        row_null = conn.execute(text(lot_sql), {"lot": None}).all()
    assert [None if r[0] is None else int(r[0]) for r in row_lot] == [777, None, None]
    assert [None if r[0] is None else int(r[0]) for r in row_zero] == [500, None, None]
    assert [None if r[0] is None else int(r[0]) for r in row_null] == [500, None, None]
    assert "book_value_cents::numeric / s.on_hand" in expr
    assert "s.cost_source IS NULL" in expr
    assert "s.cost_source IN ('missing', 'conflict') THEN NULL" in lot_expr
    with pytest.raises(ValueError, match="必须是合法 SQL 别名标识符"):
        snapshot_effective_unit_cost_sql("s; drop", "p")


def test_resolve_tenant_v2_runtime_priority_and_path_fence(tmp_path: Path) -> None:
    tid = "t-wo54-priority"
    root = tmp_path
    _write_lock(root / tid, tid, cloud=True)
    ctx, used = resolve_tenant_v2_runtime(root, tid)
    assert ctx is not None
    assert used == root / tid
    assert ctx.is_pure_on_premise is False

    import shutil

    shutil.rmtree(root / tid)
    _write_lock(root / "tenants" / tid, tid, cloud=True)
    ctx2, used2 = resolve_tenant_v2_runtime(root, tid)
    assert ctx2 is not None
    assert used2 == root / "tenants" / tid

    shutil.rmtree(root / "tenants" / tid)
    _write_lock(root / "customers" / tid, tid, cloud=True)
    ctx3, used3 = resolve_tenant_v2_runtime(root, tid)
    assert ctx3 is not None
    assert used3 == root / "customers" / tid

    shutil.rmtree(root / "customers" / tid)
    _write_lock(root, tid, cloud=True)
    ctx4, used4 = resolve_tenant_v2_runtime(root, tid)
    assert ctx4 is not None
    assert used4 == root

    with pytest.raises(ValueError, match="疑似路径穿越"):
        resolve_tenant_v2_runtime(root, "../evil")
    with pytest.raises(ValueError, match="疑似路径穿越"):
        resolve_tenant_v2_runtime(root, "t/../../evil")


def test_strip_invisible_and_ctrl_removes_cf_and_control_chars() -> None:
    raw = "a\u200bb\u00adc\u2060d\u2066e\ufefff\x00g\x1fh\x7fi"
    assert strip_invisible_and_ctrl(raw) == "abcdefghi"
    assert strip_invisible_and_ctrl("正常文本") == "正常文本"


def test_action_customer_binding_guard_and_time_anchors(seed, as_role) -> None:
    t = seed.tenant_id
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name,"
                    " batch_hash) VALUES (:t, now(), 'wo54-act', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"act-{t}"},
            ).scalar_one()
        )
        c1 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '信号结算店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        c2 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '他店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_payments"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  amount_cents, batch_id)"
                " VALUES (:t, 'PAY-WO54-SIG', :d, now(), :c1, 100000, :b)"
            ),
            {"t": t, "d": today, "c1": c1, "b": bid},
        )
        db.commit()

    with seed.session() as admin_s:
        sig_bind = admin_s.execute(
            text(
                "INSERT INTO sig_signal_events"
                " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                "  billing_customer_id, severity, title, detail)"
                " VALUES (:t, 'wo54-bind', 'sf_01', 'customer', :eid, :cid,"
                "  'critical', '超授信', '应收超限') RETURNING signal_id"
            ),
            {"t": t, "eid": str(c1), "cid": c1},
        ).scalar_one()
        with (
            pytest.raises(IntegrityError, match="must match signal billing_customer_id"),
            admin_s.begin_nested(),
        ):
            admin_s.execute(
                    text(
                        "INSERT INTO act_action_records"
                        " (tenant_id, signal_id, card_id, selected_option, owner_role,"
                        "  owner_user_id, billing_customer_id, status, verification_level,"
                        "  due_date)"
                        " VALUES (:t, :sid, 'SC-07', 'opt_credit_hold_review', 'finance',"
                        "  'fin-1', :c2, 'open', 'A_direct_erp_doc', :due)"
                    ),
                    {"t": t, "sid": sig_bind, "c2": c2, "due": today},
                )
        admin_s.commit()

    # 行动绑定为空允许插入；UPDATE 试图改绑他店必须被 UPDATE 守卫以 check_violation 拦截
    with seed.session() as admin_s:
        null_bc_id = int(
            admin_s.execute(
                text(
                    "INSERT INTO act_action_records"
                    " (tenant_id, signal_id, card_id, selected_option, owner_role,"
                    "  owner_user_id, billing_customer_id, status, verification_level,"
                    "  due_date)"
                    " VALUES (:t, :sid, 'SC-07', 'opt_credit_hold_review', 'finance',"
                    "  'fin-1', NULL, 'open', 'A_direct_erp_doc', :due)"
                    " RETURNING action_id"
                ),
                {"t": t, "sid": sig_bind, "due": today},
            ).scalar_one()
        )
        admin_s.commit()
    with as_role(t, "fin-1", "finance") as s:
        with (
            pytest.raises(IntegrityError, match="must match signal billing_customer_id"),
            s.begin_nested(),
        ):
            s.execute(
                    text(
                        "UPDATE act_action_records SET billing_customer_id = :c2"
                        " WHERE action_id = :aid"
                    ),
                    {"c2": c2, "aid": null_bc_id},
                )
        s.commit()

    # 核验函数信号结算主体优先：调用侧传入他店 p_bc 不得覆盖信号结算主体
    with seed.session() as db:
        ev = json.dumps(
            {
                "erp_doc_nos": ["PAY-WO54-SIG"],
                "doc_type": "payment",
                "verified_at": today.isoformat(),
                "confidence_tier": "level_a_erp_verified",
            },
            ensure_ascii=False,
        )
        db.execute(
            text(
                "SELECT public.fn_verify_action_evidence_in_db("
                " :t, :sid, 'A_direct_erp_doc', :bc, CAST(:ev AS jsonb), 'fin-1')"
            ),
            {"t": t, "sid": sig_bind, "bc": c2, "ev": ev},
        )
        db.commit()

    # Level B：行动创建当天不得把 as_of_date 回拨到创建日之前
    with seed.session() as db:
        bid_prod = int(
            db.execute(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"), {"t": t}
            ).scalar_one()
        )
        prod = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-WO54-LB', '动销品', '饮品') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        for idx, od in enumerate(
            (today - timedelta(days=1), today, today)
        ):
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, order_status, batch_id)"
                        " VALUES (:t, :dn, :d, now(), :cid, :cid, 'confirmed', :b)"
                        " RETURNING order_id"
                    ),
                    {
                        "t": t,
                        "dn": f"SO-WO54-LB-{idx}",
                        "d": od,
                        "cid": c1,
                        "b": bid_prod,
                    },
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '瓶', 1, 1000, '瓶', 1)"
                ),
                {"t": t, "o": oid, "p": prod},
            )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        up = upsert_signal_event(
            s,
            t,
            dedup_key="wo54-lb",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(c1),
            billing_customer_id=c1,
            severity="high",
            title="停购观察",
            detail="待验证动销恢复",
        )
        act_lb = create_action_from_signal(
            s,
            t,
            signal_id=up.signal_id,
            card_id="SC-05",
            selected_option="opt_rep_visit",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=today + timedelta(days=3),
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
        )
        bad_ev = json.dumps(
            {
                "confidence_tier": "level_b_indirect_observation",
                "computed_by_server": True,
                "as_of_date": (today - timedelta(days=1)).isoformat(),
                "observation_window_days": 1,
                "metric_key": "order_count",
                "baseline_value": 0,
                "observed_value": 1,
            }
        )
        with (
            pytest.raises(Exception, match="earlier than action/signal creation date"),
            s.begin_nested(),
        ):
            s.execute(
                    text(
                        "UPDATE act_action_records"
                        " SET status = 'verified_closed', closed_at = now(),"
                        "     closed_by = 'boss-1', verification_evidence = CAST(:ev AS jsonb)"
                        " WHERE action_id = :aid"
                    ),
                    {"aid": act_lb.action_id, "ev": bad_ev},
                )
        good_ev = json.dumps(
            {
                "confidence_tier": "level_b_indirect_observation",
                "computed_by_server": True,
                "as_of_date": today.isoformat(),
                "observation_window_days": 1,
                "metric_key": "order_count",
                "baseline_value": 1,
                "observed_value": 2,
            }
        )
        s.execute(
            text(
                "UPDATE act_action_records"
                " SET status = 'verified_closed', closed_at = now(),"
                "     closed_by = 'boss-1', verification_evidence = CAST(:ev AS jsonb)"
                " WHERE action_id = :aid"
            ),
            {"aid": act_lb.action_id, "ev": good_ev},
        )
        s.commit()

    # Level A 单据下界锚定 today-30：回拨 verified_at 不能拉开 60 天旧单窗口
    with seed.session() as db:
        bid_po = int(
            db.execute(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"), {"t": t}
            ).scalar_one()
        )
        prod_po = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-WO54-PO', '补货品', '饮品') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        po_old = int(
            db.execute(
                text(
                    "INSERT INTO std_purchase_orders"
                    " (tenant_id, doc_no, business_date, posted_at, supplier_name,"
                    "  po_status, batch_id)"
                    " VALUES (:t, 'PO-WO54-OLD', :d, now(), '测试厂', 'confirmed', :b)"
                    " RETURNING po_id"
                ),
                {"t": t, "d": today - timedelta(days=45), "b": bid_po},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_purchase_order_lines"
                " (tenant_id, po_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :po, :p, '箱', 1, 1000, '箱', 1)"
            ),
            {"t": t, "po": po_old, "p": prod_po},
        )
        db.commit()
    with as_role(t, "boss-1", "boss") as s:
        up_po = upsert_signal_event(
            s,
            t,
            dedup_key="wo54-po",
            signal_code="S1",
            entity_type="product",
            entity_id="SKU-WO54-PO",
            severity="high",
            title="缺货",
            detail="补货验证",
        )
        act_po = create_action_from_signal(
            s,
            t,
            signal_id=up_po.signal_id,
            card_id="SC-01",
            selected_option="opt_emergency_po",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=today + timedelta(days=3),
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "inventory_ready"},
        )
        old_ev = json.dumps(
            {
                "erp_doc_nos": ["PO-WO54-OLD"],
                "doc_type": "purchase_order",
                "verified_at": (today - timedelta(days=20)).isoformat(),
                "confidence_tier": "level_a_erp_verified",
            }
        )
        with pytest.raises(Exception, match="Level A ERP document"), s.begin_nested():
            s.execute(
                    text(
                        "UPDATE act_action_records"
                        " SET status = 'verified_closed', closed_at = now(),"
                        "     closed_by = 'boss-1', verification_evidence = CAST(:ev AS jsonb)"
                        " WHERE action_id = :aid"
                    ),
                    {"aid": act_po.action_id, "ev": old_ev},
                )
        s.commit()


def test_fin_fee_ledger_subsidy_double_count_check_constraint(seed) -> None:
    t = seed.tenant_id
    with seed.session() as db:
        db.execute(
            text(
                "INSERT INTO fin_fee_ledger"
                " (tenant_id, period, counterparty, item_name,"
                "  subsidy_already_in_book_cost, confirmed_comp_cents)"
                " VALUES (:t, '2026-11', '厂家甲', '允许项', TRUE, 0)"
            ),
            {"t": t},
        )
        db.commit()
        with (
            pytest.raises(IntegrityError, match="ck_fin_fee_ledger_no_subsidy_double_count"),
            db.begin_nested(),
        ):
            db.execute(
                    text(
                        "INSERT INTO fin_fee_ledger"
                        " (tenant_id, period, counterparty, item_name,"
                        "  subsidy_already_in_book_cost, confirmed_comp_cents)"
                        " VALUES (:t, '2026-11', '厂家乙', '净价双计', TRUE, 50000)"
                    ),
                    {"t": t},
                )


def test_p4_p1_1_local_basic_rejects_tunnel_proxy_headers_and_public_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-#1：Tunnel/反代（peer=127.0.0.1 但带转发头或公网 Host）禁止使用本机 Basic Auth。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _LOCAL_PW)
    monkeypatch.delenv("SMB_LOCAL_BASIC_ALLOW_NON_LOOPBACK", raising=False)
    monkeypatch.delenv("SMB_TRUSTED_PROXY_CIDRS", raising=False)
    monkeypatch.delenv("SMB_TRUSTED_REAL_IP_HEADER", raising=False)

    app = create_app(
        config_dir=tmp_path,
        local_identity=("t-basic-tunnel", "boss-1", "boss"),
        allowed_hosts=["127.0.0.1", "localhost", "testserver", "erp.example.com"],
    )
    cli = TestClient(app, client=("127.0.0.1", 54321))
    # 1) 模拟 cloudflared tunnel（未配置 SMB_TRUSTED_PROXY_CIDRS）：peer 仍是 127.0.0.1
    for hdrs in (
        {"X-Forwarded-For": "203.0.113.7"},
        {"CF-Connecting-IP": "203.0.113.7"},
        {"CF-Ray": "8f1234567890-SJC"},
        {"Via": "1.1 caddy"},
        {"Host": "erp.example.com"},
    ):
        resp = cli.get("/api/workbench/radar/summary", auth=("boss-1", _LOCAL_PW), headers=hdrs)
        assert resp.status_code == 403, f"headers={hdrs} 应拦截 Basic Auth，实际 {resp.status_code}"

    # 2) rate_limit.resolve_client_ip 在可信代理开启但未显式信任 X-Real-IP 时，不采信伪造 X-Real-IP
    monkeypatch.setenv("SMB_TRUSTED_PROXY_CIDRS", "127.0.0.1/32")
    req_real_ip = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"X-Real-IP": "198.51.100.42"},
    )
    assert resolve_client_ip(req_real_ip) == "127.0.0.1"  # type: ignore[arg-type]
    monkeypatch.setenv("SMB_TRUSTED_REAL_IP_HEADER", "1")
    assert resolve_client_ip(req_real_ip) == "198.51.100.42"  # type: ignore[arg-type]


def test_p4_p1_7_setup_blocks_headerless_proxy_host_and_requires_bootstrap_token_when_exposed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-#7：无转发头反代公网 Host 及公网/局域网暴露态下 /setup 强制核验本机初始化口令。"""
    from shangmao.api import auth_routes

    monkeypatch.delenv("SMB_ALLOW_REMOTE_SETUP", raising=False)
    monkeypatch.delenv("SMB_SETUP_TOKEN", raising=False)
    monkeypatch.delenv("SMB_PUBLIC_BASE_URL", raising=False)

    app = create_app(
        config_dir=tmp_path,
        allowed_hosts=["127.0.0.1", "localhost", "testserver", "erp.example.com"],
    )
    cli = TestClient(app, client=("127.0.0.1", 54321))
    setup_body = {
        "tenant_id": "t-p1-7",
        "username": "intruder",
        "display_name": "抢注者",
        "password": "IntruderPass2026!",
        "role": "boss",
    }
    # 1) 无任何转发头，但带公网 Host 或公网 Origin -> /api/auth/setup 和 /local-enter 均 403
    r_host = cli.post(
        "/api/auth/setup",
        headers={**_CSRF, "Host": "erp.example.com", "Origin": "http://erp.example.com"},
        json=setup_body,
    )
    assert r_host.status_code == 403
    r_enter_host = cli.get("/local-enter", headers={"Host": "erp.example.com"})
    assert r_enter_host.status_code == 403

    # 2) 公网/局域网暴露态（无头 frp/ssh -R 伪造 Host=127.0.0.1 且无转发头）必须核验本机口令
    monkeypatch.setenv("SMB_PUBLIC_BASE_URL", "https://erp.example.com")
    exposed_app = create_app(
        config_dir=tmp_path,
        bound_host="0.0.0.0",
        allowed_hosts=["127.0.0.1", "localhost", "testserver", "erp.example.com"],
    )
    exp_cli = TestClient(exposed_app, client=("127.0.0.1", 54321))
    r_no_tok = exp_cli.post(
        "/api/auth/setup",
        headers={**_CSRF, "Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:8000"},
        json=setup_body,
    )
    assert r_no_tok.status_code == 403
    assert "本机一次性口令" in r_no_tok.json()["detail"]

    tok_file = tmp_path / ".setup_bootstrap_token"
    assert tok_file.is_file()
    tok_val = tok_file.read_text(encoding="utf-8").strip()
    assert len(tok_val) >= 32

    # 错口令拒绝
    r_bad_tok = exp_cli.post(
        "/api/auth/setup",
        headers={
            **_CSRF,
            "Host": "127.0.0.1:8000",
            "Origin": "http://127.0.0.1:8000",
            "X-SMB-Setup-Token": "wrong-token",
        },
        json=setup_body,
    )
    assert r_bad_tok.status_code == 403

    # 正确口令通过口令校验（由 mock bootstrap_initial_admin 返回可控 422 确认已放行）
    def _deny(**_kwargs: object) -> object:
        raise auth_routes.AuthError("token-accepted", status_code=422)

    monkeypatch.setattr(auth_routes, "bootstrap_initial_admin", _deny)
    r_ok_tok = exp_cli.post(
        "/api/auth/setup",
        headers={**_CSRF, "Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:8000"},
        json={**setup_body, "setup_token": tok_val},
    )
    assert r_ok_tok.status_code == 422
    assert r_ok_tok.json()["detail"] == "token-accepted"


def test_p2_w1_1_trusted_proxy_middleware_cf_and_proto_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W1-P2-1：真实 ASGI 链路下 TrustedProxyMiddleware 保留原始对端，使 CF-Connecting-IP 生效。"""
    monkeypatch.setenv("SMB_TRUSTED_PROXY_CIDRS", "127.0.0.1/32")
    monkeypatch.setenv("SMB_TRUSTED_CLOUDFLARE_PROXY", "1")
    app = create_app(config_dir=tmp_path, allowed_hosts=["127.0.0.1", "testserver"])

    @app.get("/_test_ip")
    def _echo_ip(request: Request) -> dict[str, str]:
        return {
            "resolved": resolve_client_ip(request),
            "client": request.client.host if request.client else "",
            "scheme": request.url.scheme,
        }

    cli = TestClient(app, client=("127.0.0.1", 50000))
    r = cli.get(
        "/_test_ip",
        headers={
            "X-Forwarded-For": "198.51.100.9, 127.0.0.1",
            "CF-Connecting-IP": "203.0.113.77",
            "X-Forwarded-Proto": "https",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["resolved"] == "203.0.113.77"
    assert body["client"] == "203.0.113.77"
    assert body["scheme"] == "https"


def test_p2_w1_2_3_4_0039_legacy_reject_non_customer_block_and_level_a_floor(
    seed, as_role
) -> None:
    """W1-P2-2/3/4：存量错绑可驳回；非客户信号禁任意绑定；Level A 交易单据锚定创建日。"""
    from datetime import date, timedelta

    from shangmao.actions.loop import (
        create_action_from_signal,
        transition_action_status,
        upsert_signal_event,
        verify_and_close_action,
    )

    t = seed.tenant_id
    today = date.today()
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name,"
                    " batch_hash) VALUES (:t, now(), 'p2-w1', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"p2-w1-{t}"},
            ).scalar_one()
        )
        c1 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '信号主店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        c2 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '错绑他店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # 10 天前的收款与销售单（早于今日创建日）+ 今日收款单
        db.execute(
            text(
                "INSERT INTO std_payments"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  amount_cents, batch_id)"
                " VALUES (:t, 'PAY-OLD-10D', :d_old, now(), :c, 50000, :b),"
                "        (:t, 'PAY-TODAY', :d_new, now(), :c, 50000, :b)"
            ),
            {"t": t, "d_old": today - timedelta(days=10), "d_new": today, "c": c1, "b": bid},
        )
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, order_status, batch_id)"
                " VALUES (:t, 'SO-OLD-10D', :d_old, now(), :c, :c, 'confirmed', :b)"
            ),
            {"t": t, "d_old": today - timedelta(days=10), "c": c1, "b": bid},
        )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        # W1-P2-3: warehouse/tenant 与非数字 customer 信号均禁止任意 billing_customer_id
        sig_wh = upsert_signal_event(
            s,
            t,
            dedup_key="p2-wh",
            signal_code="sf_03",
            entity_type="warehouse",
            entity_id="WH-1",
            severity="high",
            title="仓盘点",
            detail="仓盘点",
        )
        with pytest.raises(ValueError, match="非客户级信号"):
            create_action_from_signal(
                s,
                t,
                signal_id=sig_wh.signal_id,
                card_id="SC-09",
                selected_option="opt_spot_inventory_count",
                owner_user_id="boss-1",
                due_date=today + timedelta(days=3),
                as_of_date=today,
                billing_customer_id=c2,
            )
        sig_nonnum = upsert_signal_event(
            s,
            t,
            dedup_key="p2-nonnum",
            signal_code="S5",
            entity_type="customer",
            entity_id="cust:default:C1",
            severity="high",
            title="非数字客户信号",
            detail="非数字客户信号",
        )
        with pytest.raises(ValueError, match="非纯数字客户 ID"):
            create_action_from_signal(
                s,
                t,
                signal_id=sig_nonnum.signal_id,
                card_id="SC-05",
                selected_option="opt_rep_visit",
                owner_user_id="boss-1",
                due_date=today + timedelta(days=3),
                as_of_date=today,
                billing_customer_id=c2,
                unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
            )

        # W1-P2-4: Level A payment & sales_order 拒绝行动创建日之前的旧单，接受创建当日单
        sig_pay = upsert_signal_event(
            s,
            t,
            dedup_key="p2-pay",
            signal_code="sf_01",
            entity_type="customer",
            entity_id=str(c1),
            billing_customer_id=c1,
            severity="high",
            title="催收",
            detail="催收",
        )
        act_pay = create_action_from_signal(
            s,
            t,
            signal_id=sig_pay.signal_id,
            card_id="SC-07",
            selected_option="opt_credit_hold_review",
            owner_user_id="boss-1",
            due_date=today + timedelta(days=3),
            as_of_date=today,
        )
        with pytest.raises(ValueError, match=r"不存在|未匹配|A 级核验失败"):
            verify_and_close_action(
                s,
                t,
                action_id=act_pay.action_id,
                closed_by="boss-1",
                as_of_date=today,
                evidence={
                    "doc_type": "payment",
                    "erp_doc_nos": ["PAY-OLD-10D"],
                    "verified_at": today.isoformat(),
                },
            )
        closed_pay = verify_and_close_action(
            s,
            t,
            action_id=act_pay.action_id,
            closed_by="boss-1",
            as_of_date=today,
            evidence={
                "doc_type": "payment",
                "erp_doc_nos": ["PAY-TODAY"],
                "verified_at": today.isoformat(),
            },
        )
        assert closed_pay.action.status == "verified_closed"

        sig_so = upsert_signal_event(
            s,
            t,
            dedup_key="p2-so",
            signal_code="S2",
            entity_type="customer",
            entity_id=str(c1),
            billing_customer_id=c1,
            severity="high",
            title="动销",
            detail="动销",
        )
        act_so = create_action_from_signal(
            s,
            t,
            signal_id=sig_so.signal_id,
            card_id="SC-02",
            selected_option="opt_channel_markdown",
            owner_user_id="boss-1",
            due_date=today + timedelta(days=3),
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "inventory_expiry_ready"},
        )
        with pytest.raises(ValueError, match=r"不存在|未匹配|A 级核验失败"):
            verify_and_close_action(
                s,
                t,
                action_id=act_so.action_id,
                closed_by="boss-1",
                as_of_date=today,
                evidence={
                    "doc_type": "sales_order",
                    "erp_doc_nos": ["SO-OLD-10D"],
                    "verified_at": today.isoformat(),
                },
            )

        # W1-P2-2: 模拟 0038 遗留的错绑客户 open 行动，升级 0039 后必须允许驳回(rejected)而非卡死
        sig_leg = upsert_signal_event(
            s,
            t,
            dedup_key="p2-leg",
            signal_code="sf_01",
            entity_type="customer",
            entity_id=str(c1),
            billing_customer_id=c1,
            severity="high",
            title="历史遗留",
            detail="历史遗留",
        )
        act_leg = create_action_from_signal(
            s,
            t,
            signal_id=sig_leg.signal_id,
            card_id="SC-07",
            selected_option="opt_credit_hold_review",
            owner_user_id="boss-1",
            due_date=today + timedelta(days=2),
            as_of_date=today,
            billing_customer_id=c1,
        )
        leg_aid = act_leg.action_id
        s.commit()

    # 通过更新信号结算客户制造存量错绑态（无需修改任何表级触发器）
    with seed.session() as db:
        db.execute(
            text(
                "UPDATE sig_signal_events SET billing_customer_id = :c2"
                " WHERE tenant_id = :t AND signal_id = :sid"
            ),
            {"t": t, "sid": sig_leg.signal_id, "c2": c2},
        )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        rej = transition_action_status(
            s,
            t,
            action_id=leg_aid,
            new_status="rejected",
            actor_user_id="boss-1",
            reason="清理历史错绑记录",
        )
        assert rej.status == "rejected"


def test_p2_w1_6_unified_lock_priority_and_dotted_tenant_id(tmp_path: Path) -> None:
    """W1-P2-6 & W3D-P2-4：允许 acme.cn 租户名，统一 resolve 与 egress 优先级与缺锁 Fail-Closed。"""
    from shangmao.security.egress import check_zero_egress_status
    from shangmao.v2_config import ConfigCandidate, compile_config, write_lock_file
    from shangmao.v2_runtime import resolve_tenant_v2_runtime

    tid = "acme.cn"
    t_dir = tmp_path / "tenants" / tid
    t_dir.mkdir(parents=True)
    # 1) tenants/<tid> 目录存在但缺锁 -> 两边同步 Fail-Closed
    st_miss = check_zero_egress_status(tid, tmp_path)
    assert st_miss.tenant_v2_locked is True
    with pytest.raises(ValueError, match="Fail-Closed"):
        resolve_tenant_v2_runtime(tmp_path, tid)

    # 2) tenants/<tid> 放纯本地锁、root/<tid> 放允许出网锁 -> 两边均以更严/高优纯本地锁为准
    c_local = compile_config(
        tid,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "pure_on_premise_template_only",
                "L1_security_and_safety_floor",
                "q_sec",
                signoff_owner="老板",
                evidence_ref="EV-1",
            )
        ],
        available_evidence_refs={"EV-1"},
        allowed_signoff_owners={"老板"},
    )
    c_remote = compile_config(
        tid,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "local_db_masked_domestic_api",
                "L1_security_and_safety_floor",
                "q_sec",
                signoff_owner="老板",
                evidence_ref="EV-2",
            )
        ],
        available_evidence_refs={"EV-2"},
        allowed_signoff_owners={"老板"},
    )
    write_lock_file(c_local, t_dir)
    r_dir = tmp_path / tid
    r_dir.mkdir(parents=True)
    write_lock_file(c_remote, r_dir)

    rt, matched_dir = resolve_tenant_v2_runtime(tmp_path, tid)
    assert rt is not None
    assert rt.is_pure_on_premise is True
    assert matched_dir == t_dir.resolve()
    assert check_zero_egress_status(tid, tmp_path).tenant_v2_locked is True

    # 3) 路径穿越仍严格拒绝
    with pytest.raises(ValueError, match="非法租户标识"):
        resolve_tenant_v2_runtime(tmp_path, "a..b")


def test_p2_w1_7_detail_page_header_only_return_reversal_and_disclosure(
    seed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """W1-P2-7：/d 订单净销剔除被无明细单头红冲冲销的退货，退货详情页明示原退货已被红冲。"""
    monkeypatch.setenv("SMB_LINK_SECRET", "wo54-test-link-secret-000000000000000000")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _LOCAL_PW)
    t = seed.tenant_id
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name,"
                    " batch_hash) VALUES (:t, now(), 'p2-d', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"p2-d-{t}"},
            ).scalar_one()
        )
        cid = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '单头退红冲店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        pid = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-P2D', '测试品', '饮品') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        oid = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-P2D-1', '2026-11-18', now(), :cid, :cid,"
                    "  'confirmed', :b) RETURNING order_id"
                ),
                {"t": t, "cid": cid, "b": bid},
            ).scalar_one()
        )
        lid = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :oid, :pid, '箱', 5, 1000, '箱', 5) RETURNING line_id"
                ),
                {"t": t, "oid": oid, "pid": pid},
            ).scalar_one()
        )
        ret_orig = int(
            db.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  return_status, header_return_amount_cents, is_reversal, batch_id)"
                    " VALUES (:t, 'RT-P2D-1', '2026-11-19', now(), :cid,"
                    "  'confirmed', 1000, FALSE, :b) RETURNING return_id"
                ),
                {"t": t, "cid": cid, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty,"
                "  source_order_id, source_line_id)"
                " VALUES (:t, :rid, :pid, '箱', 1, 1000, '箱', 1, :oid, :lid)"
            ),
            {"t": t, "rid": ret_orig, "pid": pid, "oid": oid, "lid": lid},
        )
        # 无明细单头红冲冲销 RT-P2D-1
        db.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  return_status, header_return_amount_cents, is_reversal,"
                "  original_doc_id, batch_id)"
                " VALUES (:t, 'RT-P2D-HDR-REV', '2026-11-20', now(), :cid,"
                "  'confirmed', 1000, TRUE, :orig, :b)"
            ),
            {"t": t, "cid": cid, "orig": ret_orig, "b": bid},
        )
        db.commit()

    app = create_app(config_dir=tmp_path, local_identity=(t, "boss-1", "boss"))
    client = TestClient(app)
    r_order = client.get(sign_detail_link("/d", "sales_order:SO-P2D-1"), auth=("boss-1", _LOCAL_PW))
    assert r_order.status_code == 200
    assert r_order.json()["detail"]["returns_cents"] == 0
    assert r_order.json()["detail"]["net_amount_cents"] == 5000

    r_ret = client.get(sign_detail_link("/d", "return:RT-P2D-1"), auth=("boss-1", _LOCAL_PW))
    assert r_ret.status_code == 200
    ret_det = r_ret.json()["detail"]
    assert ret_det["is_reversed"] is True
    assert ret_det["reversed_by_doc_nos"] == ["RT-P2D-HDR-REV"]
    assert "RT-P2D-HDR-REV" in ret_det["reversal_notice"]


def test_p2_w1_8_network_shorthand_ip_and_pinned_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """W1-P2-8：外网入口拦截 127.1 / 2130706433 缩写十进制 IP，DNS 校验返回可固定公网 IP。"""
    import socket

    from shangmao.auth.network_info import _assert_public_dns_target, validate_public_base_url
    from shangmao.updater.http_fetch import RemoteFetchError, _assert_global_dns

    for bad_url in ("https://127.1", "https://2130706433", "https://0x7f000001"):
        with pytest.raises(ValueError, match=r"内网|保留"):
            validate_public_base_url(bad_url)

    def _pub_dns(_host: str, port: int, **_kw: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def _priv_dns(_host: str, port: int, **_kw: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", _pub_dns)
    assert _assert_public_dns_target("bot.example.com", 443) == "93.184.216.34"
    assert _assert_global_dns("bot.example.com", 443) == "93.184.216.34"

    monkeypatch.setattr(socket, "getaddrinfo", _priv_dns)
    with pytest.raises(ValueError, match="非公网地址"):
        _assert_public_dns_target("evil.example.com", 443)
    with pytest.raises(RemoteFetchError, match="非公网地址"):
        _assert_global_dns("evil.example.com", 443)
