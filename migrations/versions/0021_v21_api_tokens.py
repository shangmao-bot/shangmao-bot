"""V21-WO-10 个人只读 API Token 独立表与安全查询函数（sys_api_tokens + fn_auth_lookup_api_token）。"""

from __future__ import annotations

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1) 个人只读 API Token 表（只存 SHA-256 摘要，绝不落明文；仅限只读 Scope）
CREATE TABLE sys_api_tokens (
    token_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id      TEXT NOT NULL,
    user_pk        BIGINT NOT NULL REFERENCES sys_users(user_pk) ON DELETE CASCADE,
    token_hash     CHAR(64) NOT NULL UNIQUE,
    token_prefix   TEXT NOT NULL DEFAULT '',
    label          TEXT NOT NULL CHECK (char_length(btrim(label)) BETWEEN 1 AND 80),
    scopes         TEXT[] NOT NULL DEFAULT ARRAY['readonly']::TEXT[]
        CHECK (scopes = ARRAY['readonly']::TEXT[]),
    expires_at     TIMESTAMPTZ NOT NULL,
    last_used_at   TIMESTAMPTZ,
    last_used_ip   TEXT NOT NULL DEFAULT '',
    revoked_at     TIMESTAMPTZ,
    revoked_reason TEXT NOT NULL DEFAULT '',
    created_by     TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX ix_sys_api_tokens_tenant_user
    ON sys_api_tokens (tenant_id, user_pk, created_at DESC);
CREATE INDEX ix_sys_api_tokens_active_hash
    ON sys_api_tokens (token_hash)
    WHERE revoked_at IS NULL;

-- ============ 全表 ENABLE + FORCE ROW LEVEL SECURITY ============
ALTER TABLE sys_api_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE sys_api_tokens FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_sys_api_tokens_admin ON sys_api_tokens
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

-- ============ 最小化 SECURITY DEFINER 令牌核验与管理函数 ============

-- 函数 1：按 SHA-256 摘要校验只读 API Token（同步校验用户活跃、未吊销、未过期）
CREATE OR REPLACE FUNCTION fn_auth_lookup_api_token(
    p_token_hash TEXT,
    p_touch      BOOLEAN DEFAULT TRUE,
    p_client_ip  TEXT DEFAULT ''
)
RETURNS TABLE(
    token_id             BIGINT,
    user_pk              BIGINT,
    tenant_id            TEXT,
    username             TEXT,
    display_name         TEXT,
    role                 TEXT,
    sales_rep_id         TEXT,
    label                TEXT,
    scopes               TEXT[],
    expires_at           TIMESTAMPTZ,
    must_change_password BOOLEAN
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_tid  BIGINT;
    v_last TIMESTAMPTZ;
BEGIN
    SELECT t.token_id, t.last_used_at
      INTO v_tid, v_last
    FROM sys_api_tokens t
    JOIN sys_users u ON u.user_pk = t.user_pk
    WHERE t.token_hash = p_token_hash
      AND t.revoked_at IS NULL
      AND t.expires_at > now()
      AND u.is_active = TRUE;

    IF v_tid IS NULL THEN
        RETURN;
    END IF;

    IF p_touch AND (v_last IS NULL OR v_last < now() - interval '60 seconds') THEN
        UPDATE sys_api_tokens
        SET last_used_at = now(),
            last_used_ip = CASE
                WHEN COALESCE(p_client_ip, '') <> '' THEN left(p_client_ip, 64)
                ELSE last_used_ip
            END
        WHERE sys_api_tokens.token_id = v_tid
          AND revoked_at IS NULL;
    END IF;

    RETURN QUERY
    SELECT t.token_id,
           u.user_pk,
           u.tenant_id,
           u.username,
           u.display_name,
           u.role,
           u.sales_rep_id,
           t.label,
           t.scopes,
           t.expires_at,
           u.must_change_password
    FROM sys_api_tokens t
    JOIN sys_users u ON u.user_pk = t.user_pk
    WHERE t.token_id = v_tid
      AND t.revoked_at IS NULL
      AND u.is_active = TRUE;
END;
$$;

-- 函数 2：签发个人只读 API Token（仅存哈希，强制绑定活跃员工与 readonly 作用域）
CREATE OR REPLACE FUNCTION fn_auth_create_api_token(
    p_tenant_id    TEXT,
    p_user_pk      BIGINT,
    p_token_hash   TEXT,
    p_token_prefix TEXT,
    p_label        TEXT,
    p_ttl_seconds  INTEGER DEFAULT 7776000,
    p_created_by   TEXT DEFAULT ''
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_tid BIGINT;
    v_ttl INTEGER := LEAST(365 * 86400, GREATEST(3600, COALESCE(p_ttl_seconds, 7776000)));
    v_lbl TEXT := left(btrim(COALESCE(p_label, '')), 80);
BEGIN
    IF char_length(v_lbl) < 1 THEN
        v_lbl := 'WorkBuddy 只读密钥';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM sys_users
        WHERE user_pk = p_user_pk
          AND tenant_id = p_tenant_id
          AND is_active = TRUE
    ) THEN
        RAISE EXCEPTION 'USER_NOT_ACTIVE';
    END IF;

    INSERT INTO sys_api_tokens (
        tenant_id, user_pk, token_hash, token_prefix, label,
        scopes, expires_at, created_by
    ) VALUES (
        p_tenant_id, p_user_pk, p_token_hash, left(COALESCE(p_token_prefix, ''), 20), v_lbl,
        ARRAY['readonly']::TEXT[], now() + make_interval(secs => v_ttl),
        left(COALESCE(p_created_by, ''), 80)
    )
    RETURNING token_id INTO v_tid;

    RETURN v_tid;
END;
$$;

-- 函数 3：按租户（或指定个人）列出只读 API Token 非敏感元数据（绝不返回 token_hash）
CREATE OR REPLACE FUNCTION fn_auth_list_api_tokens(
    p_tenant_id TEXT,
    p_user_pk   BIGINT DEFAULT NULL
)
RETURNS TABLE(
    token_id       BIGINT,
    user_pk        BIGINT,
    username       TEXT,
    display_name   TEXT,
    role           TEXT,
    user_is_active BOOLEAN,
    token_prefix   TEXT,
    label          TEXT,
    scopes         TEXT[],
    created_by     TEXT,
    created_at     TIMESTAMPTZ,
    expires_at     TIMESTAMPTZ,
    last_used_at   TIMESTAMPTZ,
    last_used_ip   TEXT,
    revoked_at     TIMESTAMPTZ,
    revoked_reason TEXT
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT t.token_id,
           u.user_pk,
           u.username,
           u.display_name,
           u.role,
           u.is_active AS user_is_active,
           t.token_prefix,
           t.label,
           t.scopes,
           t.created_by,
           t.created_at,
           t.expires_at,
           t.last_used_at,
           t.last_used_ip,
           t.revoked_at,
           t.revoked_reason
    FROM sys_api_tokens t
    JOIN sys_users u ON u.user_pk = t.user_pk
    WHERE t.tenant_id = p_tenant_id
      AND (p_user_pk IS NULL OR t.user_pk = p_user_pk)
    ORDER BY (t.revoked_at IS NULL) DESC, t.created_at DESC, t.token_id DESC
    LIMIT 200;
$$;

-- 函数 4：按 token_id 吊销单条 API Token（可选限定本人 user_pk）
CREATE OR REPLACE FUNCTION fn_auth_revoke_api_token(
    p_tenant_id TEXT,
    p_token_id  BIGINT,
    p_user_pk   BIGINT DEFAULT NULL,
    p_reason    TEXT DEFAULT 'revoked'
)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_cnt INTEGER := 0;
BEGIN
    UPDATE sys_api_tokens
    SET revoked_at = now(),
        revoked_reason = left(COALESCE(p_reason, 'revoked'), 80)
    WHERE tenant_id = p_tenant_id
      AND token_id = p_token_id
      AND (p_user_pk IS NULL OR user_pk = p_user_pk)
      AND revoked_at IS NULL;
    GET DIAGNOSTICS v_cnt = ROW_COUNT;
    RETURN v_cnt;
END;
$$;

-- 函数 5：按员工批量吊销其全部活跃 API Token（离职停用/强制下线/改岗同步生效）
CREATE OR REPLACE FUNCTION fn_auth_revoke_user_api_tokens(
    p_user_pk BIGINT,
    p_reason  TEXT DEFAULT 'user_revoked'
)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_cnt INTEGER := 0;
BEGIN
    UPDATE sys_api_tokens
    SET revoked_at = now(),
        revoked_reason = left(COALESCE(p_reason, 'user_revoked'), 80)
    WHERE user_pk = p_user_pk
      AND revoked_at IS NULL;
    GET DIAGNOSTICS v_cnt = ROW_COUNT;
    RETURN v_cnt;
END;
$$;

-- ============ 最小化库级授权（smb_sales 零直连权限，仅经由受控服务端入口） ============
GRANT SELECT, INSERT, UPDATE, DELETE ON sys_api_tokens TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE sys_api_tokens_token_id_seq TO smb_staff;

REVOKE ALL ON FUNCTION fn_auth_lookup_api_token(TEXT, BOOLEAN, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION fn_auth_create_api_token(TEXT, BIGINT, TEXT, TEXT, TEXT, INTEGER, TEXT)
    FROM PUBLIC;
REVOKE ALL ON FUNCTION fn_auth_list_api_tokens(TEXT, BIGINT) FROM PUBLIC;
REVOKE ALL ON FUNCTION fn_auth_revoke_api_token(TEXT, BIGINT, BIGINT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION fn_auth_revoke_user_api_tokens(BIGINT, TEXT) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION fn_auth_lookup_api_token(TEXT, BOOLEAN, TEXT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_create_api_token(TEXT, BIGINT, TEXT, TEXT, TEXT, INTEGER, TEXT)
    TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_list_api_tokens(TEXT, BIGINT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_revoke_api_token(TEXT, BIGINT, BIGINT, TEXT) TO smb_staff;
GRANT EXECUTE ON FUNCTION fn_auth_revoke_user_api_tokens(BIGINT, TEXT) TO smb_staff;
"""

_DOWNGRADE_SQL = """
DROP FUNCTION IF EXISTS fn_auth_revoke_user_api_tokens(BIGINT, TEXT);
DROP FUNCTION IF EXISTS fn_auth_revoke_api_token(TEXT, BIGINT, BIGINT, TEXT);
DROP FUNCTION IF EXISTS fn_auth_list_api_tokens(TEXT, BIGINT);
DROP FUNCTION IF EXISTS fn_auth_create_api_token(TEXT, BIGINT, TEXT, TEXT, TEXT, INTEGER, TEXT);
DROP FUNCTION IF EXISTS fn_auth_lookup_api_token(TEXT, BOOLEAN, TEXT);
DROP TABLE IF EXISTS sys_api_tokens;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
