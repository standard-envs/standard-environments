# infra/refinement: the private refinement service

Cloud resources for the one private service that runs beside the app
([ADR-0086](../../okf/adrs/adr-0086-refinement-service.md)). Its code and releases are in a
private repository. This root holds names only, and Deploy's log is public.

| Account | May |
|---|---|
| `ge-refinement`, the service | start Batch jobs as the job account, use the bucket, sign in to the database |
| `ge-refinement-job`, a job's VM | read the images, report to Batch, write logs |
| `ge-refinement-deployer`, the private repository's `deploy.yml` on `main` | write images, read the app's images, update the service and call it, change and run the updates job, act as the service's account |
| `ge-refinement-push`, Pub/Sub | call the service with job events |

Every job runs as the same account and works on files an agent wrote, so that account reaches no
file and no database. How a job gets its own run's data is not built yet.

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

## Close the database, once

Terraform cannot set Postgres grants. Until this has run, any database user on the instance can
connect to `refinement`. After the first apply, as a user who can create roles:

```bash
cloud-sql-proxy --port 55432 --auto-iam-authn \
  --impersonate-service-account "$(terraform -chdir=infra/control-plane/dev output -raw migrator_service_account)" \
  "$(terraform -chdir=infra/control-plane/dev output -raw instance_connection_name)" &
psql "host=127.0.0.1 port=55432 user=<migrator_database_user> dbname=refinement sslmode=disable" \
  -v service_user=ge-refinement@general-envs-poc-20260824.iam \
  -f infra/refinement/grant_refinement.sql
```

It stops before changing anything if that user cannot create roles, if Terraform has not made the
service's login, or if that login could connect to another database. It names those databases. Close
each one, or, once that is agreed, pass it in `-v left_open=<name>,<name>`.

It accepts two starting states only: a new database, or exactly what an earlier run made.
`check_roles.sql` lists that state: what each role may do, every membership to and from it, who owns
the database, its schemas and the function, every grant on them, any other right these roles were
given, and what the database holds outside people's own schemas. `public` must be empty. On any
difference the script changes nothing and names each line that is unexpected or missing. Undo those
lines and run it again. If roles with these names are left from something else, remove them all first.
After its own changes it compares once more, and undoes them if anything differs.

Whatever a person's schema holds must belong to that person, with no right to it for anyone else. The
schema alone doesn't keep others out: `pg_stats` shows them a granted table's values, and a sequence
or large object answers to its number. Only everyone's right to use a function or type may stay.
Postgres gives it to each new one, and asks for the schema's right first.

If the first run names something that nobody here made, in `public` or anywhere else, Cloud SQL may
have put it there. Don't remove it. Find out what it is and who may use it; if it is harmless, add its
line to the expected state in `check_roles.sql` with a pull request, then run the script again.

A person's role, `t2s_<32 hex digits>`, is part of that state only if `t2s_maker` made it, which
Postgres records itself, and only with the memberships and the schema that `make_owner` gives it.

The comparison can't see whether a role has a password, since only a superuser can. The script takes
any password away from its two roles, and neither can log in.

The script lets the service call `t2s_shared.make_owner('t2s_<32 hex digits>')`, which makes one
person's role and schema. The service then switches to that role, which can reach no other person's
schema. Its own login can read no table.
