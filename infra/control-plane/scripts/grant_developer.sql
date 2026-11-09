\set ON_ERROR_STOP on

-- Additive only: grant_runtime.sql also changes PUBLIC, which reaches every other database login.
GRANT CONNECT ON DATABASE :"database_name" TO :"developer_user";
GRANT USAGE ON SCHEMA public TO :"developer_user";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"developer_user";
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO :"developer_user";
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO :"developer_user";

ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator_user" IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"developer_user";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator_user" IN SCHEMA public
    GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO :"developer_user";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator_user" IN SCHEMA public
    GRANT EXECUTE ON FUNCTIONS TO :"developer_user";
