\set ON_ERROR_STOP on
-- Closes the refinement database to all but the service, and gives it one way to make a person's
-- role and schema. Run by hand (README.md, left_open too); a second run changes nothing.
\if :{?left_open} \else \set left_open '' \endif
BEGIN;
-- psql variables do not reach inside DO blocks, so they travel as settings of this transaction.
SELECT set_config('t2s.service', :'service_user', true),
       set_config('t2s.left_open', :'left_open', true) \g /dev/null
-- Every check comes before the first change.
DO $$
DECLARE admin text; open_to text; service text := current_setting('t2s.service');
BEGIN
  SELECT r INTO admin FROM unnest(ARRAY[current_user::text, 'cloudsqlsuperuser']) WITH ORDINALITY AS c(r, n)
    JOIN pg_roles ON rolname = r WHERE rolcreaterole AND pg_has_role(current_user, r, 'SET') ORDER BY n LIMIT 1;
  IF admin IS NULL THEN
    RAISE EXCEPTION 'STOP, nothing changed: % cannot create roles, itself or through cloudsqlsuperuser. Run this as a user who can.',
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
    RAISE EXCEPTION 'STOP, nothing changed: the service could also connect to: %. Close each one, or name it in left_open if that was agreed.',
      open_to;
  END IF;
  PERFORM set_config('t2s.admin', admin, true);
END $$;
SELECT current_setting('t2s.admin') AS admin \gset
SET LOCAL ROLE :"admin";
-- t2s_maker is the only role here that may create roles, and nobody can sign in as it.
SELECT format('CREATE ROLE %I NOLOGIN CREATEROLE', 't2s_maker') WHERE to_regrole('t2s_maker') IS NULL \gexec
SELECT format('CREATE ROLE %I NOLOGIN', 't2s_logins') WHERE to_regrole('t2s_logins') IS NULL \gexec
GRANT t2s_maker TO CURRENT_USER WITH SET TRUE, INHERIT FALSE;
-- t2s_logins may become any person's role, because the service answers for whoever the app's signed
-- claim names. No job's login belongs in it: a job works on files an agent wrote.
GRANT t2s_logins TO :"service_user";
REVOKE ALL ON DATABASE :"database_name" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"database_name" TO t2s_logins;
GRANT CREATE ON DATABASE :"database_name" TO t2s_maker;
CREATE SCHEMA IF NOT EXISTS t2s_shared;
GRANT USAGE ON SCHEMA t2s_shared TO PUBLIC;
GRANT CREATE ON SCHEMA t2s_shared TO t2s_maker;
CREATE EXTENSION IF NOT EXISTS vector SCHEMA t2s_shared;
-- Runs as t2s_maker, so the service can make a person's role and nothing else. The lock lets two first
-- writes at once make one role.
SET LOCAL ROLE t2s_maker;
CREATE OR REPLACE FUNCTION t2s_shared.make_owner(owner text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF owner IS NULL OR owner !~ '^t2s_[0-9a-f]{32}$' THEN
    RAISE EXCEPTION 'not an owner name' USING ERRCODE = 'invalid_parameter_value';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended(owner, 0));
  IF to_regrole(owner) IS NULL THEN
    EXECUTE format('CREATE ROLE %I NOLOGIN', owner);
    EXECUTE format('GRANT %I TO CURRENT_USER WITH SET TRUE, INHERIT FALSE', owner);
    EXECUTE format('GRANT %I TO t2s_logins WITH SET TRUE, INHERIT FALSE', owner);
    EXECUTE format('CREATE SCHEMA %I AUTHORIZATION %I', owner, owner);
  END IF;
END $f$;
REVOKE ALL ON FUNCTION t2s_shared.make_owner(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION t2s_shared.make_owner(text) TO t2s_logins;
RESET ROLE;
DO $$
DECLARE others text;
BEGIN
  -- A REVOKE by someone who doesn't own the database only warns, and the one above leaves named roles.
  SELECT string_agg(DISTINCT coalesce(rolname, 'every login'), ', ') INTO others
    FROM pg_database, aclexplode(coalesce(datacl, acldefault('d', datdba))) LEFT JOIN pg_roles r ON r.oid = grantee
   WHERE datname = current_database() AND grantee <> ALL (ARRAY[datdba, 't2s_logins'::regrole, 't2s_maker'::regrole]);
  IF others IS NOT NULL THEN
    RAISE EXCEPTION 'STOP, rolled back: % can still reach %. Its owner must take that away.', others, current_database();
  END IF;
  -- Whoever made t2s_logins holds a membership that only lets it add members.
  SELECT string_agg(DISTINCT member::regrole::text, ', ') INTO others FROM pg_auth_members
   WHERE roleid = 't2s_logins'::regrole AND (inherit_option OR set_option)
     AND member <> to_regrole(quote_ident(current_setting('t2s.service')));
  IF others IS NOT NULL THEN
    RAISE EXCEPTION 'STOP, rolled back: % can open every person''s schema through t2s_logins. Take that away.', others;
  END IF;
END $$;
COMMIT;
