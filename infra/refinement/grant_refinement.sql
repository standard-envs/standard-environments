\set ON_ERROR_STOP on
-- Closes the refinement database to all but the service and its jobs, and gives the service the only ways to make
-- or remove a person and a job's login. Run by hand (README.md, left_open too); a second run changes nothing.
\if :{?left_open} \else \set left_open '' \endif
BEGIN;
-- psql variables do not reach inside DO blocks, so they travel as settings of this transaction.
SELECT set_config('t2s.service', :'service_user', true),
       set_config('t2s.left_open', :'left_open', true),
       set_config('t2s.changed', '', true) \g /dev/null
-- Every check comes before the first change.
DO $$
DECLARE open_to text; service text := current_setting('t2s.service');
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'cloudsqlsuperuser' AND rolcreaterole AND NOT rolsuper
                  AND pg_has_role(current_user, oid, 'SET')) THEN
    RAISE EXCEPTION 'STOP, nothing changed: % cannot create roles through cloudsqlsuperuser. Run this as a user who can.',
      current_user;
  END IF;
  IF to_regrole(quote_ident(service)) IS NULL THEN
    RAISE EXCEPTION 'STOP, nothing changed: no database user named %. Apply the Terraform root first.', service;
  END IF;
  SELECT string_agg(datname, ', ') INTO open_to FROM pg_database
   WHERE datallowconn AND datname <> current_database()
     AND datname <> ALL (string_to_array(current_setting('t2s.left_open'), ','))
     AND has_database_privilege(service, datname, 'CONNECT');
  IF open_to IS NOT NULL THEN
    RAISE EXCEPTION 'STOP, nothing changed: the service could also connect to: %. README.md, "Close the database, once", says which to leave open.',
      open_to;
  END IF;
END $$;
\ir check_roles.sql
SET LOCAL ROLE cloudsqlsuperuser;
-- Else whoever makes a role could also be given it under other terms than the ones below.
SET LOCAL createrole_self_grant = '';
-- t2s_maker is the only role here that may create roles, and nobody can sign in as it.
SELECT format('CREATE ROLE %I NOLOGIN CREATEROLE', 't2s_maker') WHERE to_regrole('t2s_maker') IS NULL \gexec
SELECT format('CREATE ROLE %I NOLOGIN', 't2s_logins') WHERE to_regrole('t2s_logins') IS NULL \gexec
SELECT format('CREATE ROLE %I NOLOGIN', 't2s_jobs') WHERE to_regrole('t2s_jobs') IS NULL \gexec
-- Only a superuser can see whether a role has a password, so take away any there may be.
ALTER ROLE t2s_maker PASSWORD NULL;
ALTER ROLE t2s_logins PASSWORD NULL;
ALTER ROLE t2s_jobs PASSWORD NULL;
GRANT t2s_maker TO CURRENT_USER WITH SET TRUE, INHERIT FALSE;
-- t2s_logins may become any person's role, because the service answers for whoever the app's signed
-- claim names. No job's login belongs in it: a job works on files an agent wrote.
GRANT t2s_logins TO :"service_user" WITH SET TRUE, INHERIT TRUE;
-- What every job's login may do by itself: connect.
GRANT t2s_jobs TO t2s_maker WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;
REVOKE ALL ON DATABASE :"DBNAME" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"DBNAME" TO t2s_logins, t2s_jobs;
GRANT CREATE ON DATABASE :"DBNAME" TO t2s_maker;
CREATE SCHEMA IF NOT EXISTS t2s_shared;
GRANT USAGE ON SCHEMA t2s_shared TO PUBLIC;
GRANT CREATE ON SCHEMA t2s_shared TO t2s_maker;
CREATE EXTENSION IF NOT EXISTS vector SCHEMA t2s_shared;
-- These run as t2s_maker, whoever calls them, and change roles one call at a time: COMMENT ON ROLE t2s_jobs takes a
-- lock on the role itself, comment or none, that only t2s_maker can keep. Any job can take an advisory lock and
-- hold it, so none is used here.
SET LOCAL ROLE t2s_maker;
-- Makes a person's role and schema, and <owner>_rows, the role their jobs work as: it changes rows and makes nothing.
CREATE OR REPLACE FUNCTION t2s_shared.make_owner(owner text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET createrole_self_grant = '' AS $f$
DECLARE rows_role text := owner || '_rows'; rel text;
BEGIN
  IF owner IS NULL OR owner !~ '^t2s_[0-9a-f]{32}$' THEN
    RAISE EXCEPTION 'not an owner name' USING ERRCODE = 'invalid_parameter_value';
  END IF;
  IF to_regrole(owner) IS NOT NULL AND to_regrole(rows_role) IS NOT NULL THEN
    RETURN;
  END IF;
  COMMENT ON ROLE t2s_jobs IS NULL;
  IF to_regrole(owner) IS NULL THEN
    EXECUTE format('CREATE ROLE %I NOLOGIN', owner);
    EXECUTE format('GRANT %I TO CURRENT_USER WITH SET TRUE, INHERIT FALSE', owner);
    EXECUTE format('GRANT %I TO t2s_logins WITH SET TRUE, INHERIT FALSE', owner);
    EXECUTE format('CREATE SCHEMA %I AUTHORIZATION %I', owner, owner);
  END IF;
  IF to_regrole(rows_role) IS NULL THEN
    EXECUTE format('CREATE ROLE %I NOLOGIN', rows_role);
    -- Only the person may grant what is theirs, so t2s_maker has the person's rights for these three.
    EXECUTE format('GRANT %I TO CURRENT_USER WITH INHERIT TRUE', owner);
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', owner, rows_role);
    -- The service's tables have no sequence. Skip standalone service-only tables on legacy upgrades.
    FOR rel IN SELECT c.relname FROM pg_catalog.pg_class c
      WHERE c.relnamespace = to_regnamespace(owner) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
        AND NOT (c.relname IN ('owner_setting_evidence', 'owner_request_evidence', 'owner_artifact_intents')
                 AND c.relkind = 'r' AND NOT c.relispartition
                 AND NOT EXISTS (SELECT FROM pg_catalog.pg_inherits WHERE inhrelid = c.oid OR inhparent = c.oid)) LOOP
      EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE, MAINTAIN ON TABLE %I.%I TO %I', owner, rel, rows_role);
    END LOOP;
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE, MAINTAIN ON TABLES TO %I',
      owner, owner, rows_role);
    EXECUTE format('GRANT %I TO CURRENT_USER WITH INHERIT FALSE', owner);
  END IF;
END $f$;
-- Closes a job's login: it can't sign in and has no right left. The job's sessions end first, because an
-- open transaction in which it changed its own password would hold this up for as long as the job likes.
CREATE OR REPLACE FUNCTION t2s_shared.shut_job(job text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET lock_timeout = 0 AS $f$
DECLARE login text := 't2s_job_' || job; held text;
BEGIN
  IF job IS NULL OR job !~ '^[0-9a-f]{32}$' THEN
    RAISE EXCEPTION 'not a job' USING ERRCODE = 'invalid_parameter_value';
  END IF;
  COMMENT ON ROLE t2s_jobs IS NULL;
  IF to_regrole(login) IS NULL THEN
    RETURN false;
  END IF;
  PERFORM pg_stat_clear_snapshot();
  PERFORM pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = login;
  -- Measured on a scratch server on 2026-12-23, never met in use: a job that signs in again just here and changes
  -- its own password holds this up for as long as it likes. An error means "not yet": call it again.
  -- One that only signs in again just here keeps its rows role until drop_job, called next, ends its session.
  SET LOCAL lock_timeout = '1s';
  EXECUTE format('ALTER ROLE %I NOLOGIN PASSWORD NULL', login);
  FOR held IN SELECT rolname FROM pg_auth_members JOIN pg_roles r ON r.oid = roleid WHERE member = to_regrole(login) LOOP
    EXECUTE format('REVOKE %I FROM %I', held, login);
  END LOOP;
  RETURN true;
END $f$;
-- Ends a closed login's sessions, which frees their locks, and drops it. False while a session is still there: it
-- waits 5 s for each (57 ms was the longest seen, 2026-12-22). One it can't drop stays closed, with a warning.
CREATE OR REPLACE FUNCTION t2s_shared.drop_job(job text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET lock_timeout = 0 AS $f$
DECLARE login text := 't2s_job_' || job;
BEGIN
  IF job IS NULL OR job !~ '^[0-9a-f]{32}$' THEN
    RAISE EXCEPTION 'not a job' USING ERRCODE = 'invalid_parameter_value';
  END IF;
  IF (SELECT rolcanlogin FROM pg_roles WHERE rolname = login) THEN
    RAISE EXCEPTION 'close the login first' USING ERRCODE = 'object_not_in_prerequisite_state';
  END IF;
  PERFORM pg_stat_clear_snapshot();
  PERFORM pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE usename = login;
  PERFORM pg_stat_clear_snapshot();
  IF EXISTS (SELECT FROM pg_stat_activity WHERE usename = login) THEN
    RAISE WARNING 'job %: a session has not ended', job;
    RETURN false;
  END IF;
  COMMENT ON ROLE t2s_jobs IS NULL;
  -- Measured on a scratch server on 2026-12-23, never met in use: a job that names this login in an open
  -- transaction holds the drop up until that job ends.
  SET LOCAL lock_timeout = '1s';
  IF to_regrole(login) IS NOT NULL THEN
    EXECUTE format('DROP OWNED BY %I', login);
    EXECUTE format('DROP ROLE %I', login);
  END IF;
  RETURN true;
EXCEPTION WHEN lock_not_available OR out_of_memory OR undefined_object OR internal_error OR dependent_objects_still_exist THEN
  IF to_regrole(login) IS NOT NULL THEN
    RAISE WARNING 'job %: its closed login could not be dropped: %', job, SQLERRM;
  END IF;
  RETURN true;
END $f$;
-- A login for one job, which works as the person's rows role. Only the first call sets its password (as SCRAM, so
-- the server never sees it) and its end. It first drops logins past their end; one that can't be holds up nobody.
CREATE OR REPLACE FUNCTION t2s_shared.open_job(job text, owner text, verifier text, until timestamptz) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET createrole_self_grant = '' AS $f$
DECLARE login text := 't2s_job_' || job; rows_role text := owner || '_rows'; old text;
BEGIN
  IF (job ~ '^[0-9a-f]{32}$' AND owner ~ '^t2s_[0-9a-f]{32}$' AND isfinite(until)
      AND verifier ~ '^SCRAM-SHA-256\$[0-9]+:[A-Za-z0-9+/]+=*\$[A-Za-z0-9+/]+=*:[A-Za-z0-9+/]+=*$') IS NOT TRUE THEN
    RAISE EXCEPTION 'not a job' USING ERRCODE = 'invalid_parameter_value';
  END IF;
  COMMENT ON ROLE t2s_jobs IS NULL;
  IF to_regrole(rows_role) IS NULL THEN
    RAISE EXCEPTION 'no such owner' USING ERRCODE = 'invalid_parameter_value';
  END IF;
  FOR old IN SELECT substr(rolname, 9) FROM pg_roles WHERE rolname ~ '^t2s_job_[0-9a-f]{32}$' AND rolname <> login
              AND (rolvaliduntil < now() OR NOT rolcanlogin) LOOP
    BEGIN
      PERFORM t2s_shared.shut_job(old);
      PERFORM t2s_shared.drop_job(old);
    EXCEPTION WHEN OTHERS THEN
      RAISE WARNING 'job %: its old login could not be closed: %', old, SQLERRM;
    END;
  END LOOP;
  -- One that is closed or past its end stays so: the service asks Batch before and after this call if the
  -- job is at work.
  IF to_regrole(login) IS NULL THEN
    -- No limit on its connections, on purpose: gcp-control-plane.md has what one job was seen to hold.
    EXECUTE format('CREATE ROLE %I LOGIN NOINHERIT PASSWORD %L VALID UNTIL %L', login, verifier, until);
    EXECUTE format('GRANT %I TO CURRENT_USER WITH INHERIT TRUE, SET FALSE', login);  -- to end its sessions
    EXECUTE format('GRANT %I TO %I WITH SET TRUE, INHERIT FALSE', rows_role, login);
    EXECUTE format('GRANT t2s_jobs TO %I WITH INHERIT TRUE, SET FALSE', login);
  END IF;
  RETURN login;
END $f$;
-- Removes a person: their jobs' logins, then everything they own and both roles. False if there is no
-- such person. The person's own role goes first: it gave the other its rights.
CREATE OR REPLACE FUNCTION t2s_shared.drop_owner(owner text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET createrole_self_grant = '' SET lock_timeout = 0 AS $f$
DECLARE rows_role text := owner || '_rows'; name text;
BEGIN
  IF owner IS NULL OR owner !~ '^t2s_[0-9a-f]{32}$' THEN
    RAISE EXCEPTION 'not an owner name' USING ERRCODE = 'invalid_parameter_value';
  END IF;
  COMMENT ON ROLE t2s_jobs IS NULL;
  IF to_regrole(owner) IS NULL THEN
    RETURN false;
  END IF;
  -- By then the service has ended each open job's login in a transaction of its own, so none signs in
  -- again here.
  FOR name IN SELECT substr(rolname, 9) FROM pg_auth_members JOIN pg_roles m ON m.oid = member
               WHERE roleid = to_regrole(rows_role) AND rolname ~ '^t2s_job_[0-9a-f]{32}$' LOOP
    PERFORM t2s_shared.shut_job(name);
    IF NOT t2s_shared.drop_job(name) THEN
      RAISE EXCEPTION 'job % still has a session', name USING ERRCODE = 'object_in_use';
    END IF;
  END LOOP;
  SET LOCAL lock_timeout = '1s';  -- as in drop_job; it can be called again
  FOREACH name IN ARRAY ARRAY[owner, rows_role] LOOP
    EXECUTE format('GRANT %I TO CURRENT_USER WITH INHERIT TRUE', name);
    EXECUTE format('DROP OWNED BY %I', name);
    EXECUTE format('DROP ROLE %I', name);
  END LOOP;
  RETURN true;
END $f$;
REVOKE ALL ON FUNCTION t2s_shared.make_owner(text), t2s_shared.drop_owner(text), t2s_shared.shut_job(text),
  t2s_shared.drop_job(text), t2s_shared.open_job(text, text, text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION t2s_shared.make_owner(text), t2s_shared.drop_owner(text), t2s_shared.shut_job(text),
  t2s_shared.drop_job(text), t2s_shared.open_job(text, text, text, timestamptz) TO t2s_logins;
-- The people an earlier version of this script let in have no role for their jobs yet.
SELECT t2s_shared.make_owner(rolname) FROM pg_roles WHERE rolname ~ '^t2s_[0-9a-f]{32}$' \g /dev/null
RESET ROLE;
SELECT set_config('t2s.changed', 'yes', true) \g /dev/null
\ir check_roles.sql
COMMIT;
