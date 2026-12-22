-- Stops unless the roles and grants are exactly what grant_refinement.sql makes or, before its first
-- change, a new database with none of its roles and no t2s_shared. It runs before and after that script.
DO $$
DECLARE
  after boolean := current_setting('t2s.changed', true) IS NOT DISTINCT FROM 'yes';
  made boolean := after OR EXISTS (SELECT FROM pg_roles WHERE rolname IN ('t2s_maker', 't2s_logins'))
                        OR to_regnamespace('t2s_shared') IS NOT NULL;
  difference text;
BEGIN
  WITH
  -- pg_database_owner always means whoever owns the database.
  who(oid, name) AS (
    SELECT 0::oid, 'everyone' UNION ALL
    SELECT oid, CASE WHEN oid = 10 THEN 'the first superuser' WHEN rolname = 'pg_database_owner' THEN 'cloudsqlsuperuser'
      ELSE rolname END FROM pg_roles
  ),
  -- A person's name alone passes nothing: Postgres itself records t2s_maker as the role's creator.
  person(name) AS (SELECT rolname FROM pg_roles WHERE rolname ~ '^t2s_[0-9a-f]{32}$'),
  ours(oid, name) AS (
    SELECT oid, rolname FROM pg_roles
     WHERE rolname IN ('t2s_maker', 't2s_logins', current_setting('t2s.service')) OR rolname IN (SELECT name FROM person)
  ),
  acl(object, items) AS (
    SELECT 'the database', coalesce(datacl, acldefault('d', datdba)) FROM pg_database WHERE datname = current_database()
    UNION ALL SELECT 'schema ' || nspname, coalesce(nspacl, acldefault('n', nspowner)) FROM pg_namespace
      WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
    UNION ALL SELECT 'function ' || proname, coalesce(proacl, acldefault('f', proowner)) FROM pg_proc p
      WHERE pronamespace = to_regnamespace('t2s_shared')
        AND NOT EXISTS (SELECT FROM pg_depend WHERE classid = 'pg_proc'::regclass AND objid = p.oid AND deptype = 'e')
  ),
  actual(line) AS (
    SELECT format('role %s may: %s', name, concat_ws(', ', CASE WHEN rolcanlogin THEN 'log in' END,
        CASE WHEN rolsuper THEN 'do anything' END, CASE WHEN rolcreaterole THEN 'create roles' END,
        CASE WHEN rolcreatedb THEN 'create databases' END, CASE WHEN rolreplication THEN 'replicate' END,
        CASE WHEN rolbypassrls THEN 'pass row rules' END, CASE WHEN rolinherit THEN 'inherit' END))
      FROM ours JOIN pg_roles USING (oid)
    -- Cloud SQL puts each service account's login in cloudsqliamserviceaccount itself.
    UNION ALL SELECT format('%s is in %s: %s, by %s', m.name, r.name, concat_ws(', ', CASE WHEN admin_option THEN 'admin' END,
        CASE WHEN inherit_option THEN 'inherit' END, CASE WHEN set_option THEN 'set' END), g.name)
      FROM pg_auth_members a JOIN who m ON m.oid = member JOIN who r ON r.oid = roleid JOIN who g ON g.oid = grantor
     WHERE (member IN (SELECT oid FROM ours) OR roleid IN (SELECT oid FROM ours))
       AND NOT (m.name = current_setting('t2s.service') AND r.name = 'cloudsqliamserviceaccount' AND NOT admin_option)
    UNION ALL SELECT 'the database belongs to ' || name FROM pg_database JOIN who ON who.oid = datdba
      WHERE datname = current_database()
    UNION ALL SELECT format('schema %s belongs to %s', nspname, name) FROM pg_namespace n JOIN who ON who.oid = nspowner
      WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
    UNION ALL SELECT format('%s: %s to %s, by %s%s', object, privilege_type, e.name, g.name,
        CASE WHEN is_grantable THEN ', who may pass it on' END)
      FROM acl, aclexplode(items) x JOIN who e ON e.oid = x.grantee JOIN who g ON g.oid = x.grantor
    -- What each schema holds, of any kind, but an extension's parts. Left out: Postgres's own schemas,
    -- and a person's, which only that person's role may use (compared above).
    UNION ALL SELECT format('%s holds %s %s', nspname, i.type, i.identity)
      FROM pg_depend d JOIN pg_namespace n ON refclassid = 'pg_namespace'::regclass AND refobjid = n.oid,
           pg_identify_object(d.classid, d.objid, d.objsubid) i
     WHERE nspname !~ '^pg_' AND nspname <> 'information_schema' AND nspname NOT IN (SELECT name FROM person)
       AND NOT EXISTS (SELECT FROM pg_depend e WHERE (e.classid, e.objid) = (d.classid, d.objid) AND e.deptype = 'e')
    -- What a login could use outside every schema. A large object that a person made is that person's.
    UNION ALL SELECT format('the database holds %s %s', i.type, i.identity)
      FROM (SELECT 'pg_language'::regclass, oid FROM pg_language WHERE oid >= 16384
            UNION ALL SELECT 'pg_foreign_data_wrapper'::regclass, oid FROM pg_foreign_data_wrapper
            UNION ALL SELECT 'pg_foreign_server'::regclass, oid FROM pg_foreign_server
            UNION ALL SELECT 'pg_largeobject'::regclass, l.oid FROM pg_largeobject_metadata l JOIN pg_roles o ON o.oid = lomowner
              WHERE rolname NOT IN (SELECT name FROM person)) x(class, id), pg_identify_object(class, id, 0) i
    UNION ALL SELECT format('function %s belongs to %s, runs as %s, %s', proname, name,
        CASE WHEN prosecdef THEN 'its owner' ELSE 'its caller' END, array_to_string(proconfig, ', '))
      FROM pg_proc p JOIN who ON who.oid = proowner WHERE pronamespace = to_regnamespace('t2s_shared')
        AND NOT EXISTS (SELECT FROM pg_depend WHERE classid = 'pg_proc'::regclass AND objid = p.oid AND deptype = 'e')
    UNION ALL SELECT format('new objects (%s) of %s start with %s', defaclobjtype, name, defaclacl)
      FROM pg_default_acl JOIN who ON who.oid = defaclrole
  ),
  expected(line) AS (
    SELECT unnest(ARRAY[
      format('role %s may: log in, inherit', current_setting('t2s.service')),
      'the database belongs to cloudsqlsuperuser',
      'the database: CREATE to cloudsqlsuperuser, by cloudsqlsuperuser',
      'the database: CONNECT to cloudsqlsuperuser, by cloudsqlsuperuser',
      'the database: TEMPORARY to cloudsqlsuperuser, by cloudsqlsuperuser',
      'schema public belongs to cloudsqlsuperuser',
      'schema public: CREATE to cloudsqlsuperuser, by cloudsqlsuperuser',
      'schema public: USAGE to cloudsqlsuperuser, by cloudsqlsuperuser',
      'schema public: USAGE to everyone, by cloudsqlsuperuser'])
    UNION ALL SELECT unnest(ARRAY[
      'the database: CONNECT to everyone, by cloudsqlsuperuser',
      'the database: TEMPORARY to everyone, by cloudsqlsuperuser']) WHERE NOT made
    UNION ALL SELECT unnest(ARRAY[
      'role t2s_maker may: create roles, inherit',
      'role t2s_logins may: inherit',
      'cloudsqlsuperuser is in t2s_maker: admin, by the first superuser',
      'cloudsqlsuperuser is in t2s_maker: set, by cloudsqlsuperuser',
      'cloudsqlsuperuser is in t2s_logins: admin, by the first superuser',
      format('%s is in t2s_logins: inherit, set, by cloudsqlsuperuser', current_setting('t2s.service')),
      'the database: CONNECT to t2s_logins, by cloudsqlsuperuser',
      'the database: CREATE to t2s_maker, by cloudsqlsuperuser',
      'schema t2s_shared belongs to cloudsqlsuperuser',
      'schema t2s_shared: CREATE to cloudsqlsuperuser, by cloudsqlsuperuser',
      'schema t2s_shared: USAGE to cloudsqlsuperuser, by cloudsqlsuperuser',
      'schema t2s_shared: USAGE to everyone, by cloudsqlsuperuser',
      'schema t2s_shared: CREATE to t2s_maker, by cloudsqlsuperuser',
      't2s_shared holds extension vector',
      't2s_shared holds function t2s_shared.make_owner(pg_catalog.text)',
      'function make_owner belongs to t2s_maker, runs as its owner, search_path=pg_catalog, pg_temp, createrole_self_grant=',
      'function make_owner: EXECUTE to t2s_maker, by t2s_maker',
      'function make_owner: EXECUTE to t2s_logins, by t2s_maker']) WHERE made
    UNION ALL SELECT format(f, name) FROM person, unnest(ARRAY[
      'role %1$s may: inherit',
      't2s_maker is in %1$s: admin, by the first superuser',
      't2s_maker is in %1$s: set, by t2s_maker',
      't2s_logins is in %1$s: set, by t2s_maker',
      'schema %1$s belongs to %1$s',
      'schema %1$s: CREATE to %1$s, by %1$s',
      'schema %1$s: USAGE to %1$s, by %1$s']) f WHERE made
  )
  SELECT string_agg(E'\n  ' || line, '' ORDER BY line) INTO difference FROM (
    SELECT 'not expected: ' || line AS line FROM (SELECT line FROM actual EXCEPT ALL SELECT line FROM expected) a
    UNION ALL SELECT 'missing: ' || line FROM (SELECT line FROM expected EXCEPT ALL SELECT line FROM actual) b) c;
  IF difference IS NOT NULL THEN
    RAISE EXCEPTION 'STOP, %. The roles and grants differ from what this script makes:%',
      CASE WHEN after THEN 'rolled back' ELSE 'nothing changed' END, difference
      USING HINT = 'Undo each unexpected line and run this again. If the roles are left from something else, remove them all first.';
  END IF;
END $$;
