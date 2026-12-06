-- 数据库角色与扩展初始化脚本（幂等，支持动态库名与 SMB_PG_APP_PASSWORD 环境变量）。
-- 角色分工：
--   postgres   超级用户，表的所有者。只用于迁移和测试造数，应用永不使用。
--   smb_app    应用连接使用的登录角色。不是任何表的所有者，不能绕过行级安全。
--   smb_staff  组角色：老板、财务、运营、供应链、管理员的库内身份，可见全部列。
--   smb_sales  组角色：业务员的库内身份，按表、按列授权（看不到成本类列）。
-- 口令默认值仅用于本机开发容器，生产或局域网部署必须通过 SMB_PG_APP_PASSWORD 覆盖。
\set env_app_pw ''
\getenv env_app_pw SMB_PG_APP_PASSWORD
SELECT set_config(
    'smb.init_app_pw',
    COALESCE(NULLIF(:'env_app_pw', ''), 'smb_app_local_dev'),
    false
);

DO $$
DECLARE
    v_app_pw text := current_setting('smb.init_app_pw', true);
    v_db     text := current_database();
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smb_app') THEN
        EXECUTE format(
            'CREATE ROLE smb_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT PASSWORD %L',
            v_app_pw
        );
    ELSE
        EXECUTE format(
            'ALTER ROLE smb_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT PASSWORD %L',
            v_app_pw
        );
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smb_staff') THEN
        CREATE ROLE smb_staff NOLOGIN NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smb_sales') THEN
        CREATE ROLE smb_sales NOLOGIN NOBYPASSRLS;
    END IF;

    GRANT smb_staff, smb_sales TO smb_app WITH INHERIT FALSE, SET TRUE;
    EXECUTE format('GRANT CONNECT, TEMP ON DATABASE %I TO smb_app', v_db);
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN
        CREATE EXTENSION IF NOT EXISTS vector;
    END IF;
END $$;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

GRANT USAGE ON SCHEMA public TO smb_app, smb_staff, smb_sales;

-- 以后由 postgres 新建的表默认对 smb_staff 开放读写。
-- smb_sales 不设默认授权：新表对业务员默认不可见，需要的表在迁移里逐张授权。
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO smb_staff;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO smb_staff;
