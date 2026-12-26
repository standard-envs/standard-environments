# infra/refinement: the private refinement service

Cloud resources for the one private service that runs beside the app
([ADR-0086](../../okf/adrs/adr-0086-refinement-service.md)). Its code and releases are in a
private repository. This root holds names only, and Deploy's log is public.

| Account | May |
|---|---|
| `ge-refinement`, the service | start Batch jobs as the job account, use the bucket, sign in to the database |
| `ge-refinement-job`, a job's VM | read the images, report to Batch, write logs, call the service, open the way to the database server |
| `ge-refinement-deployer`, the private repository's `deploy.yml` on `main` | write images, read the app's images, update the service and call it, change and run the updates job, act as the service's account |
| `ge-refinement-push`, Pub/Sub | call the service with job events |

Every job runs as the same account and works on files an agent wrote, so that account can read no
file, no table and no secret. `cloudsql.client`, for this one database server, lets the proxy on its
VM reach it; the account has no user there. A job asks the service for its own run's access, with
the identity token Google signs for its VM. The service checks with Batch that the VM is that job's
and that the job hasn't ended. It then gives three things, for that job only: a key for the app's
internal routes, a login on its owner's rows, and a storage token that creates files in the job's
folder and reads its run's. The token can't be taken back, and lasts an hour at most.

The service closes the login, and ends its sessions, when it hears that the job ended. A login whose job's
end it never hears of can't sign in any more once the job's longest time is over, counted from when Batch
says the job began, or from its first ask if Batch hasn't said so yet. That ends no session that is open.
What ends a login, a session and its locks, and what doesn't, is in one table in the private repository's
documents.

A hijacked job can still read and change all of its owner's ordinary rows, in all of that owner's workflows, as
long as it can sign in or has a session; only the service-only `owner_setting_evidence` table below is excluded
from `<owner>_rows`. Postgres shares its advisory locks across the database, so it
can also hold up another person's work by taking a lock under their name. Nothing limits what one job's
login uses of the server, which the app's own database shares: its connections, its table of locks and
its disk. On a scratch server with 400 connections one login filled the table of locks in half a second.
Then nobody could sign in to any database there or write to one, and the service couldn't close the
login, until that login's own session was over. A restart of the server ends it too. Rows fill the disk
as well as large objects do.

A file deleted from the bucket is gone at once, with no copy to restore.

The app's API (`ge-dev-runtime`) and worker (`ge-batch-worker`) may call the service, and the
worker pulls its own copy of the job events.

## Apply

Deploy applies this root with each release, last (`infra/terraform-roots.toml`). It needs two
secrets, `TF_VAR_REFINEMENT_REPOSITORY` and `TF_VAR_REFINEMENT_REPOSITORY_ID`; without them the
plan fails. Terraform makes the service and the updates job with placeholder images. It then ignores
their templates and the service's traffic, which belong to the private repository's deploy.

`ge-refinement-updates` is a Cloud Run job that updates the database's tables. It runs as the
service's account, and only when a release starts it.

## The jobs' secret

The service works out each job's key and password from the secret `ge-refinement-job-keys` and the
job's id, and stores neither. Terraform makes the secret empty. Before the first job, add a value that
nobody sees:

```bash
openssl rand -base64 32 | gcloud secrets versions add ge-refinement-job-keys --data-file=-
```

To replace it, run the same command and release the service with the new version's number. A job keeps
the version it started with, so leave the old one enabled until the last of those jobs has ended, then
destroy it. Anyone who reads a version can work out the passwords of the jobs that started with it.

## Close the database, once

Terraform cannot set Postgres grants. Until this has run, any database user on the instance can
connect to `refinement`. After the first apply, run the script as a user who can create roles, the
migrator `ge-dev-migrator`.

The commands below need `gcloud` signed in (`gcloud auth login`) with an account that may act as the migrator, the
`operator_impersonator_member` of `infra/control-plane/dev`. `gcloud` makes two short-lived tokens as
the migrator and the proxy gets them in its environment. The proxy's own
`--impersonate-service-account` would start from application default credentials instead. Where those
act as another account, as on beast (`ge-dev-runtime`), that account would need the right to act as
the migrator, and the migrator's IAM policy does not give it that.

From the repository's root, start the proxy:

```bash
migrator=ge-dev-migrator@general-envs-poc-20260824.iam.gserviceaccount.com
if access_token="$(gcloud auth print-access-token --impersonate-service-account="$migrator")" &&
  login_token="$(gcloud sql generate-login-token --impersonate-service-account="$migrator")"; then
  CSQL_PROXY_TOKEN="$access_token" CSQL_PROXY_LOGIN_TOKEN="$login_token" \
    mise exec -- cloud-sql-proxy --port 55432 --auto-iam-authn general-envs-poc-20260824:us-east1:ge-dev-pg &
fi
unset access_token login_token
```

Once it says it is ready for new connections, run the script, then stop the proxy:

```bash
psql "host=127.0.0.1 port=55432 user=ge-dev-migrator@general-envs-poc-20260824.iam dbname=refinement sslmode=disable" \
  -v service_user=ge-refinement@general-envs-poc-20260824.iam \
  -f infra/refinement/grant_refinement.sql
```

These commands have not been run with the migrator. They were run on beast on 2026-12-25 with the
read-only account `ge-dev-db-dump` in the migrator's place and one `SELECT` instead of the script.

The script changes who may use `refinement`, and no other database. There, only the service, its jobs'
logins and the members of `cloudsqlsuperuser` keep a way in.

It stops before changing anything if that user cannot create roles, if Terraform has not made the
service's login, or if that login could connect to another database. It names those databases. On
`ge-dev-pg` they can be `postgres`, `template1`, `alert_triage` and Google's own `cloudsqladmin`. Leave
these open: closing one takes the way in from every login that has no right of its own there, the app's
too. Name the ones it listed and run it again, as in
`-v left_open=postgres,template1,alert_triage,cloudsqladmin`. If it names `ge`, `temporal` or
`temporal_visibility`, which their own scripts close, or any other, stop and ask.

The service's login and each job's can then connect to the databases left open. There they can do what
every login can: read the catalogs, which name tables and logins, and take up disk. They can't read a
table that isn't open to everyone. This ran on a scratch Postgres only, not on Cloud SQL.

It accepts three starting states only: a new database, exactly what an earlier run made, or exactly
what its version from before jobs had logins made, with people already in it.
`check_roles.sql` lists that state: what each role may do, every membership to and from it, who owns
the database, its schemas and the functions, every grant on them, any other right these roles were
given, and what the database holds outside people's own schemas. `public` must be empty. On any
difference the script changes nothing and names each line that is unexpected or missing. Undo those
lines and run it again. If roles with these names are left from something else, remove them all first.
After its own changes it compares once more, and undoes them if anything differs.

Whatever a person's schema holds must belong to that person, with no right to it for anyone else but
their jobs' role, which may read and change the rows of every table and view except a standalone
ordinary table named `owner_setting_evidence` in that person's schema. The schema alone
doesn't keep others out: `pg_stats` shows them a granted table's values, and a sequence or large
object answers to its number. Only everyone's right to use a function or type may stay.
Postgres gives it to each new one, and asks for the schema's right first.

### Service-only `owner_setting_evidence`

Current script behavior:

- `check_roles.sql` omits `<owner>_rows` from expected grants only when `owner_setting_evidence` is a
  standalone ordinary table (`relkind = 'r'` and `NOT relispartition`) in `<owner>`'s schema. Any
  other name, any other schema, and any view, materialized view, partitioned table, child partition,
  or foreign table named `owner_setting_evidence` still require the five `<owner>_rows` privileges.
- `check_roles.sql` keeps all actual ownership, table-level ACL, single-column ACL, `pg_shdepend`,
  schema, and default-ACL reporting unchanged. Any table or column grant on `<owner>.owner_setting_evidence`
  to `<owner>_rows`, `PUBLIC`, or any other non-owner role stops the script.
- When `t2s_shared.make_owner` creates `<owner>_rows` (for a new owner or a pre-jobs upgrade), it
  grants `<owner>_rows` on each pre-existing relation (`relkind IN ('r', 'p', 'v', 'm', 'f')`) except
  a standalone ordinary table `<owner>.owner_setting_evidence`. When both `<owner>` and `<owner>_rows`
  already exist, `make_owner` returns without changing grants. `ALTER DEFAULT PRIVILEGES` still grants
  `<owner>_rows` on all future tables created in `<owner>`.
- These scripts create no table and pass both before `<owner>.owner_setting_evidence` exists and after
  it exists when owned by `<owner>` with zero non-owner and `PUBLIC` grants.

Requirements for the later hosted writer (separate private work):

- Because `ALTER DEFAULT PRIVILEGES` grants `<owner>_rows` on new tables at creation time, the writer
  must run `CREATE TABLE` and `REVOKE ALL ON TABLE <owner>.owner_setting_evidence FROM <owner>_rows, PUBLIC`
  as `<owner>` in the same PostgreSQL transaction.
- Inside the owner's save transaction (running as `<owner>` with the ordinary settings write), record
  only direct owner saves and clears after checking that `<owner>.owner_setting_evidence` exists as a
  standalone ordinary table with zero non-owner and `PUBLIC` grants. If it is absent or misgranted,
  keep ordinary settings saves working and record no trusted evidence.
- Delete matching rows in hosted workflow/lane removals. Account removal (`t2s_shared.drop_owner`)
  already drops all objects owned by `<owner>`.

Sources, version order, and unverified scope:

- `infra/refinement/grant_refinement.sql` and `infra/refinement/check_roles.sql` live in this
  repository. Operators apply `grant_refinement.sql` to `refinement` by hand as `ge-dev-migrator`;
  the private release pipeline checks out both SQL files at its pinned app commit for its scratch
  table-update check, not for production grants.
- Apply the updated `grant_refinement.sql` to `refinement` and advance the private pin before
  releasing a private version that creates `owner_setting_evidence`. Do not authorize access from
  `owner_setting_evidence` until every serving and rollback revision records saves and clears, and
  infer no authority from rows written before that point.
- Verified only on disposable local PostgreSQL 18 with synthetic roles. Not applied to Cloud SQL
  `ge-dev-pg`, no live roles or production tables were read or modified, and the app commit used for
  any prior manual production `grant_refinement.sql` run is not recorded in this repository.

If the first run names something that nobody here made, in `public` or anywhere else, Cloud SQL may
have put it there. Don't remove it. Find out what it is and who may use it; if it is harmless, add its
line to the expected state in `check_roles.sql` with a pull request, then run the script again.

A person's role, `t2s_<32 hex digits>`, is part of that state only if `t2s_maker` made it, which
Postgres records itself, and only with the memberships and the schema that `make_owner` gives it.

The comparison can't see whether a role has a password, since only a superuser can. The script takes
any password away from its three roles, and none can log in.

The script lets the service call five functions in `t2s_shared`, and no job's login can call any:

| Function | Does |
|---|---|
| `make_owner(owner)` | makes one person's role, `t2s_<32 hex digits>`, their schema, and `<owner>_rows`, the role their jobs work as |
| `open_job(job, owner, verifier, until)` | makes one job's login, `t2s_job_<32 hex digits>`; asking again changes neither its password nor its end |
| `shut_job(job)` | ends its sessions and takes away its password and rights; it fails after 1 s when the job gets back in meanwhile, and can be called again |
| `drop_job(job)` | frees what its sessions still held and drops it, in a transaction of its own after `shut_job` |
| `drop_owner(owner)` | ends the person's jobs, then removes everything they have here; it fails when another job holds it up, and can be called again; the service calls it when the app asks it to remove a person |

The service switches to a person's role, which can reach no other person's schema. Its own login can
read no table. A job's login can switch to its owner's `_rows` role and to nothing else: it can't make
a table, function or trigger, which the service would later run as somebody else.

Any login can make large objects, and only a superuser could change that. This script stops when it finds
one, and names its number, not its owner. Those a job made as itself go with its login. Tens of
thousands can't be dropped in one transaction: the login then stays closed, with no rights, and each new
job tries again and logs a warning with the job's id. Such a try can fill the server's table of locks for
a moment, and other writes fail meanwhile. Those a job made as `<owner>_rows` stay, whatever their
number. As the user above, list the roles that own some and have no job at work:

```sql
SET ROLE cloudsqlsuperuser; SET ROLE t2s_maker;
SELECT o.rolname, count(*) FROM pg_largeobject_metadata JOIN pg_roles o ON o.oid = lomowner
 WHERE NOT o.rolcanlogin AND NOT EXISTS (SELECT FROM pg_auth_members JOIN pg_roles m ON m.oid = member
                                          WHERE roleid = lomowner AND m.rolcanlogin) GROUP BY 1;
```

For each role it names, run the `SELECT` below until it says 0. Only that role's objects go: this user has
the rights of every job's login, also of one at work. The `GRANT` and the `REVOKE` are only for a role
that ends in `_rows`. A role with a job at work is named once that job has ended:

```sql
GRANT <role> TO t2s_maker WITH INHERIT TRUE;
SELECT count(lo_unlink(oid)) FROM (SELECT oid FROM pg_largeobject_metadata WHERE lomowner = '<role>'::regrole LIMIT 1000);
REVOKE <role> FROM t2s_maker GRANTED BY t2s_maker;
```
