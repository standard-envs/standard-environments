-- Stops unless the roles and grants are exactly what grant_refinement.sql makes. Before its first change they may
-- also be what its version without jobs made, or a new database with none of its roles and no t2s_shared.
DO $$
DECLARE
  after boolean := current_setting('t2s.changed', true) IS NOT DISTINCT FROM 'yes';
  made boolean := after OR EXISTS (SELECT FROM pg_roles WHERE rolname IN ('t2s_maker', 't2s_logins'))
                        OR to_regnamespace('t2s_shared') IS NOT NULL;
  jobs boolean := after OR to_regrole('t2s_jobs') IS NOT NULL;
  -- On Cloud SQL its own superuser counts as the giver of what cloudsqlsuperuser gives, and cloudsqlsuperuser does
  -- not become the admin of a role it creates. t2s_maker does, as on plain Postgres (seen with a person and jobs).
  google boolean := EXISTS (SELECT FROM pg_roles WHERE oid = 10 AND rolname = 'cloudsqladmin');
  giver text := CASE WHEN google THEN 'the first superuser' ELSE 'cloudsqlsuperuser' END;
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
  -- One job's login, and the person whose rows it may work on. A closed one has no person.
  job(name, person) AS (
    SELECT rolname, CASE WHEN rolcanlogin THEN coalesce((SELECT min(name) FROM person JOIN pg_auth_members
        ON roleid = to_regrole(name || '_rows') WHERE member = pg_roles.oid), 'nobody') END
      FROM pg_roles WHERE jobs AND rolname ~ '^t2s_job_[0-9a-f]{32}$'
  ),
  ours(oid, name) AS (
    SELECT oid, rolname FROM pg_roles
     WHERE rolname IN ('t2s_maker', 't2s_logins', 't2s_jobs', current_setting('t2s.service'))
        OR rolname IN (SELECT name FROM person UNION ALL SELECT name || '_rows' FROM person UNION ALL SELECT name FROM job)
  ),
  -- Whatever a person's schema holds or the person owns, of any kind, and each column by itself.
  theirs(class, id, sub, person) AS (
    SELECT classid, objid, sub, name FROM (
      SELECT classid, objid, name FROM pg_depend JOIN person ON refobjid = to_regnamespace(name)
        WHERE refclassid = 'pg_namespace'::regclass
      UNION SELECT classid, objid, name FROM pg_shdepend JOIN person ON refobjid = to_regrole(name)
        WHERE refclassid = 'pg_authid'::regclass AND deptype = 'o' AND classid <> 'pg_namespace'::regclass
          AND dbid IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))) x,
      LATERAL (SELECT 0 UNION ALL SELECT attnum FROM pg_attribute WHERE classid = 'pg_class'::regclass AND attrelid = objid) y(sub)
  ),
  acl(object, items) AS (
    SELECT 'the database', coalesce(datacl, acldefault('d', datdba)) FROM pg_database WHERE datname = current_database()
    -- In a new database Cloud SQL gives cloudsqlsuperuser by name what it has on public as the owner: this one entry.
    UNION ALL SELECT 'schema ' || nspname, array_remove(coalesce(nspacl, acldefault('n', nspowner)),
        CASE WHEN google AND nspname = 'public' THEN 'cloudsqlsuperuser=UC/pg_database_owner'::aclitem END) FROM pg_namespace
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
    -- Everything of a person's, whatever its kind, belongs to that person, and only its owner has a right to it.
    -- Left out: everyone's right to a function or type (README.md), and the owner of parts Postgres itself makes.
    UNION ALL SELECT format('%s %s does not belong to %s', i.type, i.identity, person)
      FROM theirs, pg_identify_object(class, id, 0) i
     WHERE sub = 0 AND NOT EXISTS (SELECT FROM pg_shdepend
       WHERE (classid, objid, refobjid, deptype) = (class, id, to_regrole(person), 'o') AND refclassid = 'pg_authid'::regclass)
       AND NOT EXISTS (SELECT FROM pg_depend WHERE (classid, objid, deptype) = (class, id, 'i'))
    UNION ALL SELECT format('%s %s: %s to %s', i.type, i.identity, privilege_type, e.name)
      FROM theirs, aclexplode(pg_get_acl(class, id, sub)) a
           JOIN who e ON e.oid = grantee, pg_identify_object(class, id, sub) i
     WHERE e.name <> person AND NOT (grantee = 0 AND class IN ('pg_proc'::regclass, 'pg_type'::regclass))
    -- Every other right one of our roles was given on anything, and everyone's on settings and tablespaces,
    -- which are in no schema. Left out: everyone's on Postgres's own schemas, which only a superuser can change.
    UNION ALL SELECT DISTINCT format('%s has a right on %s %s', who.name, i.type, i.identity)
      FROM (SELECT classid, objid, objsubid, refobjid FROM pg_shdepend
              WHERE refclassid = 'pg_authid'::regclass AND deptype = 'a' AND refobjid IN (SELECT oid FROM ours)
                AND dbid IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
                AND classid NOT IN ('pg_database'::regclass, 'pg_auth_members'::regclass)
            UNION ALL SELECT 'pg_parameter_acl'::regclass, p.oid, 0, grantee FROM pg_parameter_acl p, aclexplode(paracl) WHERE grantee = 0
            UNION ALL SELECT 'pg_tablespace'::regclass, t.oid, 0, grantee FROM pg_tablespace t, aclexplode(spcacl) WHERE grantee = 0
           ) x(class, id, sub, grantee) JOIN who ON who.oid = grantee, pg_identify_object(class, id, sub) i
    -- What each other schema holds, of any kind, but an extension's parts and Postgres's own.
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
  listed(line) AS (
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
      format('cloudsqlsuperuser is in t2s_maker: set, by %s', giver),
      'cloudsqlsuperuser is in t2s_logins: admin, by the first superuser',
      format('%s is in t2s_logins: inherit, set, by %s', current_setting('t2s.service'), giver),
      'the database: CONNECT to t2s_logins, by cloudsqlsuperuser',
      'the database: CREATE to t2s_maker, by cloudsqlsuperuser',
      'schema t2s_shared belongs to cloudsqlsuperuser',
      'schema t2s_shared: CREATE to cloudsqlsuperuser, by cloudsqlsuperuser',
      'schema t2s_shared: USAGE to cloudsqlsuperuser, by cloudsqlsuperuser',
      'schema t2s_shared: USAGE to everyone, by cloudsqlsuperuser',
      'schema t2s_shared: CREATE to t2s_maker, by cloudsqlsuperuser',
      't2s_maker has a right on schema t2s_shared',
      't2s_logins has a right on function t2s_shared.make_owner(pg_catalog.text)',
      't2s_shared holds extension vector',
      't2s_shared holds function t2s_shared.make_owner(pg_catalog.text)',
      'function make_owner belongs to t2s_maker, runs as its owner, search_path=pg_catalog, pg_temp, createrole_self_grant=',
      'function make_owner: EXECUTE to t2s_maker, by t2s_maker',
      'function make_owner: EXECUTE to t2s_logins, by t2s_maker']) WHERE made
    UNION ALL SELECT unnest(ARRAY[
      'role t2s_jobs may: inherit',
      'cloudsqlsuperuser is in t2s_jobs: admin, by the first superuser',
      format('t2s_maker is in t2s_jobs: admin, by %s', giver),
      'the database: CONNECT to t2s_jobs, by cloudsqlsuperuser']) WHERE jobs
    UNION ALL SELECT format(f, name, args, config) FROM (VALUES
        ('drop_owner', 'pg_catalog.text', ', createrole_self_grant=, lock_timeout=0'),
        ('open_job', 'pg_catalog.text,pg_catalog.text,pg_catalog.text,timestamp with time zone', ', createrole_self_grant='),
        ('shut_job', 'pg_catalog.text', ', lock_timeout=0'),
        ('drop_job', 'pg_catalog.text', ', lock_timeout=0')) x(name, args, config), unnest(ARRAY[
      't2s_logins has a right on function t2s_shared.%1$s(%2$s)',
      't2s_shared holds function t2s_shared.%1$s(%2$s)',
      'function %1$s belongs to t2s_maker, runs as its owner, search_path=pg_catalog, pg_temp%3$s',
      'function %1$s: EXECUTE to t2s_maker, by t2s_maker',
      'function %1$s: EXECUTE to t2s_logins, by t2s_maker']) f WHERE jobs
    UNION ALL SELECT format(f, name) FROM person, unnest(ARRAY[
      'role %1$s may: inherit',
      't2s_maker is in %1$s: admin, by the first superuser',
      't2s_maker is in %1$s: set, by t2s_maker',
      't2s_logins is in %1$s: set, by t2s_maker',
      'schema %1$s belongs to %1$s',
      'schema %1$s: CREATE to %1$s, by %1$s',
      'schema %1$s: USAGE to %1$s, by %1$s']) f WHERE made
    -- What a person's jobs work as: the rows role and its grants, excluding service-only tables.
    UNION ALL SELECT format(f, name) FROM person, unnest(ARRAY[
      'role %1$s_rows may: inherit',
      't2s_maker is in %1$s_rows: admin, by the first superuser',
      'schema %1$s: USAGE to %1$s_rows, by %1$s',
      '%1$s_rows has a right on schema %1$s',
      '%1$s_rows has a right on default acl for role %1$s in schema %1$s on tables',
      'new objects (r) of %1$s start with {%1$s_rows=arwdm/%1$s}']) f WHERE jobs
    UNION ALL SELECT format(f, i.type, i.identity, person) FROM theirs JOIN pg_class c ON c.oid = id,
        pg_identify_object(class, id, 0) i, unnest(ARRAY[
      '%1$s %2$s: SELECT to %3$s_rows',
      '%1$s %2$s: INSERT to %3$s_rows',
      '%1$s %2$s: UPDATE to %3$s_rows',
      '%1$s %2$s: DELETE to %3$s_rows',
      '%1$s %2$s: MAINTAIN to %3$s_rows',
      '%3$s_rows has a right on %1$s %2$s']) f
     WHERE jobs AND class = 'pg_class'::regclass AND sub = 0 AND relkind IN ('r', 'p', 'v', 'm', 'f')
       AND NOT (c.relnamespace = to_regnamespace(person)
                AND c.relname IN ('owner_setting_evidence', 'owner_request_evidence', 'owner_artifact_intents')
                AND c.relkind = 'r' AND NOT c.relispartition
                AND NOT EXISTS (SELECT FROM pg_catalog.pg_inherits WHERE inhrelid = c.oid OR inhparent = c.oid))
    -- A closed login may do nothing: format() writes a NULL as an empty text.
    UNION ALL SELECT format('role %s may: %s', name, CASE WHEN person IS NOT NULL THEN 'log in' END) FROM job
    UNION ALL SELECT format(f, name) FROM job, unnest(ARRAY[
      't2s_maker is in %1$s: admin, by the first superuser',
      't2s_maker is in %1$s: inherit, by t2s_maker']) f
    UNION ALL SELECT format(f, name, person) FROM job, unnest(ARRAY[
      '%1$s is in %2$s_rows: set, by t2s_maker',
      '%1$s is in t2s_jobs: inherit, by t2s_maker']) f WHERE person IS NOT NULL
  ),
  expected(line) AS (
    SELECT line FROM listed WHERE NOT (google AND line LIKE 'cloudsqlsuperuser is in %: admin, by the first superuser')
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
