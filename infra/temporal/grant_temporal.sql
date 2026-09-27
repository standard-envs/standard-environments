\set ON_ERROR_STOP on
-- Run as the migrator, connected to each Temporal database in turn.
-- The Temporal identity owns what it creates here and has no grant on `ge`.

REVOKE CONNECT ON DATABASE :"database_name" FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE :"database_name" TO :"temporal_user";
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO :"temporal_user";
-- The visibility schema's GIN indexes need this; only cloudsqlsuperuser may create it.
CREATE EXTENSION IF NOT EXISTS btree_gin;
