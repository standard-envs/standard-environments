\set ON_ERROR_STOP on

GRANT CONNECT ON DATABASE :"database_name" TO :"dump_user";
GRANT USAGE ON SCHEMA public TO :"dump_user";
GRANT SELECT ON ALL TABLES IN SCHEMA public TO :"dump_user";
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO :"dump_user";

ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator_user" IN SCHEMA public
    GRANT SELECT ON TABLES TO :"dump_user";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator_user" IN SCHEMA public
    GRANT SELECT ON SEQUENCES TO :"dump_user";
