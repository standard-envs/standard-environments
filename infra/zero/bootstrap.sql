-- Run as the migrator through the application's Cloud SQL connector after migrations.
-- psql variables zero_user and database_name identify the dedicated IAM runtime role.
\set ON_ERROR_STOP on
BEGIN;
ALTER ROLE :"zero_user" WITH REPLICATION;
GRANT CONNECT, CREATE ON DATABASE :"database_name" TO :"zero_user";
GRANT USAGE ON SCHEMA public TO :"zero_user";
-- The publication and its column grants come from services/zero/publication.json (bootstrap.py).
-- @zero-publication
SELECT set_sync_authorization_enabled(true);
COMMIT;
