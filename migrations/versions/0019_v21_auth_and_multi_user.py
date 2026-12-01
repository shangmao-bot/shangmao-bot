"""V21-WO-04 本地多账号、安全会话、扫码票据与登录审计底座（全表 FORCE RLS）。"""

from __future__ import annotations

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1) 本地多账号表（按 tenant_id + 归一化 username 唯一）
CREATE TABLE sys_users (
    user_pk              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id            TEXT NOT NULL,
    username             TEXT NOT NULL
        CHECK (username = lower(btrim(username)) AND char_length(username) BETWEEN 2 AND 64),
    display_name         TEXT NOT NULL CHECK (char_length(btrim(display_name)) BETWEEN 1 AND 80),
    role                 TEXT NOT NULL
        CHECK (role IN ('boss', 'finance', 'ops', 'scm', 'admin', 'sales')),
    sales_rep_id         TEXT
        CHECK (sales_rep_id IS NULL OR char_length(btrim(sales_rep_id)) BETWEEN 1 AND 64),
    password_hash        TEXT NOT NULL CHECK (char_length(password_hash) >= 32),
    is_active            BOOLEAN NOT NULL DEFAULT TRUE,
    must_change_password BOOLEAN NOT NULL DEFAULT FALSE,
    created_by           TEXT NOT NULL DEFAULT 'system',
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at        TIMESTAMPTZ,
    CONSTRAINT uq_sys_users_tenant_username UNIQUE (tenant_id, username)
);
CREATE INDEX ix_sys_users_tenant_role ON sys_users (tenant_id, role, is_active);
CREATE INDEX ix_sys_users_username ON sys_users (username);

-- 2) 安全会话与只读 API 令牌表（库内仅保存 SHA-256 哈希，不落明文令牌）
CREATE TABLE sys_sessions (
    session_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    user_pk             BIGINT NOT NULL REFERENCES sys_users(user_pk) ON DELETE CASCADE,
    token_hash          TEXT NOT NULL UNIQUE CHECK (char_length(token_hash) = 64),
    kind                TEXT NOT NULL DEFAULT 'web' CHECK (kind IN ('web', 'api_token')),
    read_only           BOOLEAN NOT NULL DEFAULT FALSE,
    label               TEXT NOT NULL DEFAULT '',
    created_ip          TEXT NOT NULL DEFAULT '',
    user_agent          TEXT NOT NULL DEFAULT '',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    idle_expires_at     TIMESTAMPTZ NOT NULL,
    absolute_expires_at TIMESTAMPTZ NOT NULL,
    revoked_at          TIMESTAMPTZ,
    revoke_reason       TEXT
);
CREATE INDEX ix_sys_sessions_tenant_user_active
    ON sys_sessions (tenant_id, user_pk, revoked_at);
CREATE INDEX ix_sys_sessions_expires
    ON sys_sessions (absolute_expires_at);

-- 3) 60 秒一次性扫码授权票据表（单次原子核销，可即时撤销）
CREATE TABLE sys_qr_login_tokens (
    qr_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id      TEXT NOT NULL,
    issuer_user_pk BIGINT NOT NULL REFERENCES sys_users(user_pk) ON DELETE CASCADE,
    target_user_pk BIGINT NOT NULL REFERENCES sys_users(user_pk) ON DELETE CASCADE,
    token_hash     TEXT NOT NULL UNIQUE CHECK (char_length(token_hash) = 64),
    expires_at     TIMESTAMPTZ NOT NULL,
    consumed_at    TIMESTAMPTZ,
    consumed_ip    TEXT,
    revoked_at     TIMESTAMPTZ,
    created_ip     TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_sys_qr_tokens_tenant_issuer
    ON sys_qr_login_tokens (tenant_id, issuer_user_pk, created_at DESC);

-- 4) 认证与账号操作审计日志（防爆破回溯与管理员排查）
CREATE TABLE sys_auth_audit_logs (
    log_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id     TEXT NOT NULL DEFAULT '',
    event_type    TEXT NOT NULL CHECK (char_length(btrim(event_type)) BETWEEN 1 AND 64),
    username      TEXT NOT NULL DEFAULT '',
    actor_user_id TEXT NOT NULL DEFAULT '',
    client_ip     TEXT NOT NULL DEFAULT '',
    user_agent    TEXT NOT NULL DEFAULT '',
    success       BOOLEAN NOT NULL DEFAULT TRUE,
    detail        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_sys_auth_audit_tenant_created
    ON sys_auth_audit_logs (tenant_id, created_at DESC);
CREATE INDEX ix_sys_auth_audit_rate_limit
    ON sys_auth_audit_logs (event_type, created_at DESC, client_ip, username);

-- ============ 全表 ENABLE + FORCE ROW LEVEL SECURITY（仅本租户 boss/admin 可直查） ============
ALTER TABLE sys_users ENABLE ROW LEVEL SECURITY;
ALTER TABLE sys_users FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_sys_users_admin ON sys_users
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

ALTER TABLE sys_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE sys_sessions FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_sys_sessions_admin ON sys_sessions
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

ALTER TABLE sys_qr_login_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE sys_qr_login_tokens FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_sys_qr_tokens_admin ON sys_qr_login_tokens
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

ALTER TABLE sys_auth_audit_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE sys_auth_audit_logs FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_sys_auth_audit_admin ON sys_auth_audit_logs
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

-- 最小权限：撤销 PUBLIC / smb_app / smb_sales 对全部认证表的直接权限
REVOKE ALL ON TABLE sys_users, sys_sessions, sys_qr_login_tokens, sys_auth_audit_logs
    FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON SEQUENCE
    sys_users_user_pk_seq,
    sys_sessions_session_id_seq,
    sys_qr_login_tokens_qr_id_seq,
    sys_auth_audit_logs_log_id_seq
    FROM PUBLIC, smb_app, smb_sales;

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    sys_users, sys_sessions, sys_qr_login_tokens, sys_auth_audit_logs
    TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE
    sys_users_user_pk_seq,
    sys_sessions_session_id_seq,
    sys_qr_login_tokens_qr_id_seq,
    sys_auth_audit_logs_log_id_seq
    TO smb_staff;

-- ============ 受限 SECURITY DEFINER 认证函数（固定 search_path，仅授 smb_staff） ============

-- 函数 1：登录前按归一化用户名（及可选租户）查询凭据行
CREATE OR REPLACE FUNCTION fn_auth_lookup_login(
    p_username  TEXT,
    p_tenant_id TEXT DEFAULT ''
)
RETURNS TABLE(
    user_pk              BIGINT,
    tenant_id            TEXT,
    username             TEXT,
    display_name         TEXT,
    role                 TEXT,
    sales_rep_id         TEXT,
    password_hash        TEXT,
    is_active            BOOLEAN,
    must_change_password BOOLEAN
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT u.user_pk,
           u.tenant_id,
           u.username,
           u.display_name,
           u.role,
           u.sales_rep_id,
           u.password_hash,
           u.is_active,
           u.must_change_password
    FROM sys_users u
    WHERE u.username = lower(btrim(p_username))
      AND (COALESCE(p_tenant_id, '') = '' OR u.tenant_id = p_tenant_id);
$$;

-- 函数 2：校验 Web Session 或 API Bearer Token 哈希，并在需要时续滑过期时间
CREATE OR REPLACE FUNCTION fn_auth_validate_session(
    p_token_hash    TEXT,
    p_kind          TEXT DEFAULT 'web',
    p_touch         BOOLEAN DEFAULT TRUE,
    p_slide_seconds INTEGER DEFAULT 28800
)
RETURNS TABLE(
    session_id           BIGINT,
    user_pk              BIGINT,
    tenant_id            TEXT,
    username             TEXT,
    display_name         TEXT,
    role                 TEXT,
    sales_rep_id         TEXT,
    kind                 TEXT,
    read_only            BOOLEAN,
    must_change_password BOOLEAN
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_sid      BIGINT;
    v_last     TIMESTAMPTZ;
    v_abs_exp  TIMESTAMPTZ;
    v_kind     TEXT;
BEGIN
    SELECT s.session_id, s.last_seen_at, s.absolute_expires_at, s.kind
      INTO v_sid, v_last, v_abs_exp, v_kind
    FROM sys_sessions s
    JOIN sys_users u ON u.user_pk = s.user_pk
    WHERE s.token_hash = p_token_hash
      AND s.kind = p_kind
      AND s.revoked_at IS NULL
      AND s.idle_expires_at > now()
      AND s.absolute_expires_at > now()
      AND u.is_active = TRUE;

    IF v_sid IS NULL THEN
        RETURN;
    END IF;

    IF p_touch AND v_kind = 'web' AND v_last < now() - interval '60 seconds' THEN
        UPDATE sys_sessions
        SET last_seen_at = now(),
            idle_expires_at = LEAST(
                v_abs_exp,
                now() + make_interval(secs => GREATEST(60, COALESCE(p_slide_seconds, 28800)))
            )
        WHERE sys_sessions.session_id = v_sid
          AND revoked_at IS NULL;
    ELSIF p_touch AND v_kind = 'api_token' AND v_last < now() - interval '60 seconds' THEN
        UPDATE sys_sessions
        SET last_seen_at = now()
        WHERE sys_sessions.session_id = v_sid
          AND revoked_at IS NULL;
    END IF;

    RETURN QUERY
    SELECT s.session_id,
           u.user_pk,
           u.tenant_id,
           u.username,
           u.display_name,
           u.role,
           u.sales_rep_id,
           s.kind,
           s.read_only,
           u.must_change_password
    FROM sys_sessions s
    JOIN sys_users u ON u.user_pk = s.user_pk
    WHERE s.session_id = v_sid
      AND s.revoked_at IS NULL
      AND u.is_active = TRUE;
END;
$$;

-- 函数 3：签发会话/只读令牌、注销单条或按用户批量作废会话、用户自助改密
CREATE OR REPLACE FUNCTION fn_auth_create_session(
    p_tenant_id        TEXT,
    p_user_pk          BIGINT,
    p_token_hash       TEXT,
    p_kind             TEXT DEFAULT 'web',
    p_read_only        BOOLEAN DEFAULT FALSE,
    p_label            TEXT DEFAULT '',
    p_client_ip        TEXT DEFAULT '',
    p_user_agent       TEXT DEFAULT '',
    p_idle_seconds     INTEGER DEFAULT 28800,
    p_absolute_seconds INTEGER DEFAULT 604800
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_sid      BIGINT;
    v_abs_sec  INTEGER := GREATEST(60, COALESCE(p_absolute_seconds, 604800));
    v_idle_sec INTEGER := LEAST(v_abs_sec, GREATEST(60, COALESCE(p_idle_seconds, 28800)));
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM sys_users
        WHERE user_pk = p_user_pk
          AND tenant_id = p_tenant_id
          AND is_active = TRUE
    ) THEN
        RAISE EXCEPTION 'USER_NOT_ACTIVE';
    END IF;

    INSERT INTO sys_sessions (
        tenant_id, user_pk, token_hash, kind, read_only, label,
        created_ip, user_agent, idle_expires_at, absolute_expires_at
    )
    VALUES (
        p_tenant_id,
        p_user_pk,
        p_token_hash,
        p_kind,
        p_read_only,
        COALESCE(p_label, ''),
        COALESCE(p_client_ip, ''),
        left(COALESCE(p_user_agent, ''), 256),
        now() + make_interval(secs => v_idle_sec),
        now() + make_interval(secs => v_abs_sec)
    )
    RETURNING session_id INTO v_sid;

    IF p_kind = 'web' THEN
        UPDATE sys_users
        SET last_login_at = now(), updated_at = now()
        WHERE user_pk = p_user_pk;
    END IF;

    RETURN v_sid;
END;
$$;

CREATE OR REPLACE FUNCTION fn_auth_revoke_sessions(
    p_token_hash      TEXT DEFAULT '',
    p_user_pk         BIGINT DEFAULT NULL,
    p_reason          TEXT DEFAULT 'logout',
    p_keep_token_hash TEXT DEFAULT ''
)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_count INTEGER := 0;
BEGIN
    IF COALESCE(p_token_hash, '') <> '' THEN
        UPDATE sys_sessions
        SET revoked_at = now(), revoke_reason = COALESCE(NULLIF(p_reason, ''), 'logout')
        WHERE token_hash = p_token_hash
          AND revoked_at IS NULL;
        GET DIAGNOSTICS v_count = ROW_COUNT;
        RETURN v_count;
    END IF;

    IF p_user_pk IS NOT NULL THEN
        UPDATE sys_sessions
        SET revoked_at = now(), revoke_reason = COALESCE(NULLIF(p_reason, ''), 'revoked')
        WHERE user_pk = p_user_pk
          AND revoked_at IS NULL
          AND (COALESCE(p_keep_token_hash, '') = '' OR token_hash <> p_keep_token_hash);
        GET DIAGNOSTICS v_count = ROW_COUNT;
        RETURN v_count;
    END IF;

    RETURN 0;
END;
$$;

CREATE OR REPLACE FUNCTION fn_auth_change_own_password(
    p_user_pk           BIGINT,
    p_new_password_hash TEXT,
    p_keep_token_hash   TEXT DEFAULT ''
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_updated INTEGER := 0;
BEGIN
    UPDATE sys_users
    SET password_hash = p_new_password_hash,
        must_change_password = FALSE,
        updated_at = now()
    WHERE user_pk = p_user_pk
      AND is_active = TRUE;
    GET DIAGNOSTICS v_updated = ROW_COUNT;
    IF v_updated = 0 THEN
        RETURN FALSE;
    END IF;

    UPDATE sys_sessions
    SET revoked_at = now(), revoke_reason = 'password_changed'
    WHERE user_pk = p_user_pk
      AND revoked_at IS NULL
      AND (COALESCE(p_keep_token_hash, '') = '' OR token_hash <> p_keep_token_hash);

    RETURN TRUE;
END;
$$;

-- 函数 4：一次性扫码授权票据（签发 / 原子核销 / 撤销）
CREATE OR REPLACE FUNCTION fn_auth_issue_qr_token(
    p_tenant_id      TEXT,
    p_issuer_user_pk BIGINT,
    p_target_user_pk BIGINT,
    p_token_hash     TEXT,
    p_ttl_seconds    INTEGER DEFAULT 60,
    p_client_ip      TEXT DEFAULT ''
)
RETURNS TABLE(qr_id BIGINT, expires_at TIMESTAMPTZ)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_issuer_role TEXT;
    v_ttl         INTEGER := LEAST(120, GREATEST(15, COALESCE(p_ttl_seconds, 60)));
BEGIN
    SELECT role INTO v_issuer_role
    FROM sys_users
    WHERE user_pk = p_issuer_user_pk
      AND tenant_id = p_tenant_id
      AND is_active = TRUE;

    IF v_issuer_role IS NULL THEN
        RAISE EXCEPTION 'ISSUER_NOT_ACTIVE';
    END IF;

    IF p_target_user_pk <> p_issuer_user_pk AND v_issuer_role NOT IN ('boss', 'admin') THEN
        RAISE EXCEPTION 'QR_TARGET_FORBIDDEN';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM sys_users
        WHERE user_pk = p_target_user_pk
          AND tenant_id = p_tenant_id
          AND is_active = TRUE
    ) THEN
        RAISE EXCEPTION 'TARGET_NOT_ACTIVE';
    END IF;

    RETURN QUERY
    INSERT INTO sys_qr_login_tokens (
        tenant_id, issuer_user_pk, target_user_pk, token_hash, expires_at, created_ip
    )
    VALUES (
        p_tenant_id,
        p_issuer_user_pk,
        p_target_user_pk,
        p_token_hash,
        now() + make_interval(secs => v_ttl),
        COALESCE(p_client_ip, '')
    )
    RETURNING sys_qr_login_tokens.qr_id, sys_qr_login_tokens.expires_at;
END;
$$;

CREATE OR REPLACE FUNCTION fn_auth_redeem_qr_token(
    p_token_hash TEXT,
    p_client_ip  TEXT DEFAULT ''
)
RETURNS TABLE(
    qr_id        BIGINT,
    user_pk      BIGINT,
    tenant_id    TEXT,
    username     TEXT,
    display_name TEXT,
    role         TEXT,
    sales_rep_id TEXT
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_qr_id     BIGINT;
    v_target_pk BIGINT;
    v_issuer_pk BIGINT;
    v_tenant    TEXT;
BEGIN
    UPDATE sys_qr_login_tokens t
    SET consumed_at = now(),
        consumed_ip = COALESCE(p_client_ip, '')
    WHERE t.token_hash = p_token_hash
      AND t.consumed_at IS NULL
      AND t.revoked_at IS NULL
      AND t.expires_at > now()
    RETURNING t.qr_id, t.target_user_pk, t.issuer_user_pk, t.tenant_id
      INTO v_qr_id, v_target_pk, v_issuer_pk, v_tenant;

    IF v_qr_id IS NULL THEN
        RETURN;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM sys_users
        WHERE sys_users.user_pk = v_issuer_pk
          AND sys_users.tenant_id = v_tenant
          AND sys_users.is_active = TRUE
    ) THEN
        RETURN;
    END IF;

    RETURN QUERY
    SELECT v_qr_id,
           u.user_pk,
           u.tenant_id,
           u.username,
           u.display_name,
           u.role,
           u.sales_rep_id
    FROM sys_users u
    WHERE u.user_pk = v_target_pk
      AND u.tenant_id = v_tenant
      AND u.is_active = TRUE;
END;
$$;

CREATE OR REPLACE FUNCTION fn_auth_revoke_qr_token(
    p_tenant_id      TEXT,
    p_qr_id          BIGINT,
    p_actor_user_pk  BIGINT,
    p_actor_is_admin BOOLEAN DEFAULT FALSE
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_updated INTEGER := 0;
BEGIN
    UPDATE sys_qr_login_tokens
    SET revoked_at = now()
    WHERE qr_id = p_qr_id
      AND tenant_id = p_tenant_id
      AND consumed_at IS NULL
      AND revoked_at IS NULL
      AND (issuer_user_pk = p_actor_user_pk OR p_actor_is_admin);
    GET DIAGNOSTICS v_updated = ROW_COUNT;
    RETURN v_updated > 0;
END;
$$;

-- 函数 5：首位管理员原子初始化（咨询锁防并发抢注）与登录审计/防爆破统计
CREATE OR REPLACE FUNCTION fn_auth_has_admin(
    p_tenant_id TEXT DEFAULT ''
)
RETURNS BOOLEAN
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT EXISTS (
        SELECT 1 FROM sys_users
        WHERE role IN ('boss', 'admin')
          AND is_active = TRUE
          AND (COALESCE(p_tenant_id, '') = '' OR tenant_id = p_tenant_id)
    );
$$;

CREATE OR REPLACE FUNCTION fn_auth_bootstrap_admin(
    p_tenant_id     TEXT,
    p_username      TEXT,
    p_display_name  TEXT,
    p_password_hash TEXT,
    p_role          TEXT DEFAULT 'boss',
    p_client_ip     TEXT DEFAULT ''
)
RETURNS TABLE(
    user_pk      BIGINT,
    tenant_id    TEXT,
    username     TEXT,
    display_name TEXT,
    role         TEXT
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
BEGIN
    IF p_role NOT IN ('boss', 'admin') THEN
        RAISE EXCEPTION 'INVALID_BOOTSTRAP_ROLE';
    END IF;

    -- 事务级咨询锁，阻断并发 /api/auth/setup 抢注
    PERFORM pg_advisory_xact_lock(781234019);

    IF EXISTS (
        SELECT 1 FROM sys_users
        WHERE sys_users.role IN ('boss', 'admin')
          AND sys_users.is_active = TRUE
    ) THEN
        RAISE EXCEPTION 'ADMIN_ALREADY_EXISTS';
    END IF;

    RETURN QUERY
    INSERT INTO sys_users (
        tenant_id, username, display_name, role, password_hash, created_by
    )
    VALUES (
        p_tenant_id,
        lower(btrim(p_username)),
        btrim(p_display_name),
        p_role,
        p_password_hash,
        'setup'
    )
    RETURNING sys_users.user_pk,
              sys_users.tenant_id,
              sys_users.username,
              sys_users.display_name,
              sys_users.role;

    INSERT INTO sys_auth_audit_logs (
        tenant_id, event_type, username, actor_user_id, client_ip, success, detail
    )
    VALUES (
        p_tenant_id,
        'setup_admin',
        lower(btrim(p_username)),
        lower(btrim(p_username)),
        COALESCE(p_client_ip, ''),
        TRUE,
        jsonb_build_object('role', p_role)
    );
END;
$$;

CREATE OR REPLACE FUNCTION fn_auth_record_audit(
    p_tenant_id     TEXT,
    p_event_type    TEXT,
    p_username      TEXT DEFAULT '',
    p_actor_user_id TEXT DEFAULT '',
    p_client_ip     TEXT DEFAULT '',
    p_user_agent    TEXT DEFAULT '',
    p_success       BOOLEAN DEFAULT TRUE,
    p_detail        JSONB DEFAULT '{}'::jsonb
)
RETURNS BIGINT
LANGUAGE sql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    INSERT INTO sys_auth_audit_logs (
        tenant_id, event_type, username, actor_user_id,
        client_ip, user_agent, success, detail
    )
    VALUES (
        COALESCE(p_tenant_id, ''),
        p_event_type,
        lower(btrim(COALESCE(p_username, ''))),
        COALESCE(p_actor_user_id, ''),
        COALESCE(p_client_ip, ''),
        left(COALESCE(p_user_agent, ''), 256),
        COALESCE(p_success, TRUE),
        COALESCE(p_detail, '{}'::jsonb)
    )
    RETURNING log_id;
$$;

CREATE OR REPLACE FUNCTION fn_auth_recent_failures(
    p_client_ip      TEXT,
    p_username       TEXT,
    p_window_seconds INTEGER DEFAULT 900
)
RETURNS TABLE(ip_failures BIGINT, user_failures BIGINT)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    WITH recent AS (
        SELECT client_ip, username, created_at
        FROM sys_auth_audit_logs
        WHERE event_type = 'login_failed'
          AND created_at >= now() - make_interval(secs => GREATEST(1, COALESCE(p_window_seconds, 900)))
    ),
    last_ok AS (
        SELECT COALESCE(
            (
                SELECT max(created_at)
                FROM sys_auth_audit_logs
                WHERE event_type = 'login_success'
                  AND username = lower(btrim(COALESCE(p_username, '')))
                  AND btrim(COALESCE(p_username, '')) <> ''
            ),
            '-infinity'::timestamptz
        ) AS ts
    )
    SELECT
        (
            SELECT count(*) FROM recent
            WHERE client_ip = COALESCE(p_client_ip, '')
              AND COALESCE(p_client_ip, '') <> ''
        ) AS ip_failures,
        (
            SELECT count(*) FROM recent, last_ok
            WHERE username = lower(btrim(COALESCE(p_username, '')))
              AND btrim(COALESCE(p_username, '')) <> ''
              AND created_at > last_ok.ts
        ) AS user_failures;
$$;

-- 严格最小权限：仅授 smb_staff，撤销 PUBLIC / smb_app / smb_sales
REVOKE ALL ON FUNCTION fn_auth_lookup_login(TEXT, TEXT) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_validate_session(TEXT, TEXT, BOOLEAN, INTEGER) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_create_session(TEXT, BIGINT, TEXT, TEXT, BOOLEAN, TEXT, TEXT, TEXT, INTEGER, INTEGER) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_revoke_sessions(TEXT, BIGINT, TEXT, TEXT) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_change_own_password(BIGINT, TEXT, TEXT) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_issue_qr_token(TEXT, BIGINT, BIGINT, TEXT, INTEGER, TEXT) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_redeem_qr_token(TEXT, TEXT) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_revoke_qr_token(TEXT, BIGINT, BIGINT, BOOLEAN) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_has_admin(TEXT) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_bootstrap_admin(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_record_audit(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BOOLEAN, JSONB) FROM PUBLIC, smb_app, smb_sales;
REVOKE ALL ON FUNCTION fn_auth_recent_failures(TEXT, TEXT, INTEGER) FROM PUBLIC, smb_app, smb_sales;

GRANT EXECUTE ON FUNCTION fn_auth_lookup_login(TEXT, TEXT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_validate_session(TEXT, TEXT, BOOLEAN, INTEGER) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_create_session(TEXT, BIGINT, TEXT, TEXT, BOOLEAN, TEXT, TEXT, TEXT, INTEGER, INTEGER) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_revoke_sessions(TEXT, BIGINT, TEXT, TEXT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_change_own_password(BIGINT, TEXT, TEXT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_issue_qr_token(TEXT, BIGINT, BIGINT, TEXT, INTEGER, TEXT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_redeem_qr_token(TEXT, TEXT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_revoke_qr_token(TEXT, BIGINT, BIGINT, BOOLEAN) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_has_admin(TEXT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_bootstrap_admin(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_record_audit(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BOOLEAN, JSONB) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_recent_failures(TEXT, TEXT, INTEGER) TO smb_staff;
"""

_DOWNGRADE_SQL = """
DROP FUNCTION IF EXISTS fn_auth_recent_failures(TEXT, TEXT, INTEGER);
DROP FUNCTION IF EXISTS fn_auth_record_audit(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BOOLEAN, JSONB);
DROP FUNCTION IF EXISTS fn_auth_bootstrap_admin(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT);
DROP FUNCTION IF EXISTS fn_auth_has_admin(TEXT);
DROP FUNCTION IF EXISTS fn_auth_revoke_qr_token(TEXT, BIGINT, BIGINT, BOOLEAN);
DROP FUNCTION IF EXISTS fn_auth_redeem_qr_token(TEXT, TEXT);
DROP FUNCTION IF EXISTS fn_auth_issue_qr_token(TEXT, BIGINT, BIGINT, TEXT, INTEGER, TEXT);
DROP FUNCTION IF EXISTS fn_auth_change_own_password(BIGINT, TEXT, TEXT);
DROP FUNCTION IF EXISTS fn_auth_revoke_sessions(TEXT, BIGINT, TEXT, TEXT);
DROP FUNCTION IF EXISTS fn_auth_create_session(TEXT, BIGINT, TEXT, TEXT, BOOLEAN, TEXT, TEXT, TEXT, INTEGER, INTEGER);
DROP FUNCTION IF EXISTS fn_auth_validate_session(TEXT, TEXT, BOOLEAN, INTEGER);
DROP FUNCTION IF EXISTS fn_auth_lookup_login(TEXT, TEXT);

DROP TABLE IF EXISTS sys_auth_audit_logs;
DROP TABLE IF EXISTS sys_qr_login_tokens;
DROP TABLE IF EXISTS sys_sessions;
DROP TABLE IF EXISTS sys_users;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
