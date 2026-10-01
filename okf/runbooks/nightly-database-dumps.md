---
type: runbook
title: "Nightly Database Dumps"
description: "Turn on, check, restore from, and copy to a Mac the nightly pg_dump of the ge database, which no rule ever deletes."
resource: "infra/db-dumps/dump.sh"
tags:
  - runbook
  - gcp
  - cloud-sql
  - database
  - backup
timestamp: "2026-10-01T17:25:06Z"
status: draft
sources:
  - resource: "infra/control-plane/dev/db_dumps.tf"
  - resource: "infra/control-plane/scripts/grant_db_dump.sql"
  - resource: "images/db-dump/Dockerfile"
  - resource: "infra/db-dumps/pull.sh"
  - resource: "infra/db-dumps/install-pull-agent.sh"
covers:
  - "infra/db-dumps/**"
  - "images/db-dump/**"
  - "infra/control-plane/dev/db_dumps.tf"
  - "infra/control-plane/scripts/grant_db_dump.sql"
  - "scripts/build_hosted_image.py"
verified:
  by: "codex/developer-onboarding"
  at: "2026-10-01T17:25:06Z"
  method: "Read-only live check: Cloud SQL backup settings enabled, seven retained backups and seven-day PITR; Cloud Run ge-dev-db-dump absent; documented GCS prefix had no matching objects. Added activation status and private restore destination. No backup activation or restore performed. Earlier: Attestation only (parity lane C, 2026-09-30): build_hosted_image.py gained _stage_clis, called only from the control-plane staging; the db-dump row and staging this runbook uses are unchanged. Earlier: #533 second review (2026-09-29): the Alembic head is read from the finished dump, not a query before it (test_the_head_is_the_one_inside_the_dump), and the stale alert is a 2-hour lookback held 24 hours so a never-seen series waits a day (tftest assert on the stale duration), both red then green; the control-plane note links this runbook. Earlier: #533 review (2026-09-29): restore.sh refuses a non-loopback server (test_only_a_local_server_is_restored_into), the alert queries use local.db_dump_job_name (test_the_alerts_watch_the_job_terraform_names), step 2 expects one account; red then green. Earlier: Opus review (2026-09-29): a named db_dump_image now requires alert_email (tftest a_job_without_an_alert_address_is_refused); pull.sh takes its bucket only from the agent, which reads terraform output db_dump_bucket, prints gcloud's error on a failed copy and writes with umask 077; restore.sh and db-dumps:restore restore only into a new ge_test_* database; test_db_dump_pull_script and test_db_dump_restore_script red then green. Earlier: Written against db_dumps.tf, grant_db_dump.sql, infra/db-dumps/{dump,pull,install-pull-agent}.sh, images/db-dump/Dockerfile and the db-dump row in build_hosted_image.py. terraform test (15 runs, 6 new) passes; test_db_dump_script (10, on a throwaway PostgreSQL 18 cluster migrated to Alembic head with Cloud SQL's role names) and test_db_dump_pull_script (9) are red on main and green here. The image was built on beast without a push: pg_dump 18.4 (18.4-1.pgdg13+1), cloud-sql-proxy 2.25.0, uid 65532. One production dump taken read-only as the runtime user during planning was 50.6 MB (gzip) in 12 s and restored cleanly. Nothing applied: the bucket, job and grant do not exist yet."
  status: pass
stale_after: "2027-03-29"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/cloud-sql-database-cutover.md"
depends_on:
  - "okf/architectures/gcp-control-plane.md"
implements: []
supersedes: []
---

# Nightly Database Dumps

## Activation status checked 2026-10-01

Cloud SQL reported backups enabled with seven retained backups and seven-day PITR.
`gcloud run jobs describe ge-dev-db-dump --region us-east1 --project
general-envs-poc-20260824` returned "Cannot find job"; the documented GCS dump
prefix matched no objects. The nightly dump workflow below requires operator
activation and has not been verified as running.

Once enabled, every night at 05:30 UTC a Cloud Run job, `ge-dev-db-dump`, runs `pg_dump --format=custom`
against `ge` on `ge-dev-pg` and writes the dump and a JSON manifest to
`gs://general-envs-poc-20260824-db-dumps/ge/YYYY/MM/ge-<UTC stamp>-<Alembic head>.{dump,json}`;
the head is read from the dump itself, so a migration committing mid-night cannot mislabel it.
Cloud SQL's own backups (seven, plus seven days of point-in-time recovery) go when the
instance or project goes; these dumps are kept until someone deletes them by hand.

## What protects a dump

- No lifecycle rule deletes anything, and there is no retention policy or lock: a person can
  still delete a dump on purpose.
- Versioning is on and soft delete keeps a deleted object for 90 days, so a mistaken delete
  or overwrite by an owner can be undone for that long.
- The job's account, `ge-dev-db-dump`, holds only `roles/storage.objectCreator` on the bucket
  and uploads with `ifGenerationMatch=0`: it can add dumps, never read, replace or delete one.
- In Postgres the same account is an IAM user with `SELECT` only (`grant_db_dump.sql`, plus
  default privileges on tables the migrator creates later).
- The bucket is ARCHIVE class, private, uniform access; Terraform has `prevent_destroy` on it.
- Deleting the whole project would take the bucket with it; the Mac pull below is the copy
  that survives that.

Before uploading, `dump.sh` refuses a `pg_dump` whose major differs from the server's, a dump
under 10 MB, a table-of-contents with fewer than 100 `TABLE DATA` entries or without
`alembic_version`. GCS's reported size and md5 must match the file.

## Alerts

`alert_email` feeds the one notification channel, shared with the main VM's connection alert.
The address is never committed: put `alert_email = "<address>"` in
`infra/control-plane/dev/local.auto.tfvars` (gitignored, loaded automatically), or export
`TF_VAR_alert_email`, for every plan and apply. A plan without it plans to delete the channel,
and once `db_dump_image` is set the plan refuses to run without it.

Two policies email it once the job exists: `ge-dev-db-dump failed` (any failed execution) and
`ge-dev-db-dump stale` (no successful execution in 26 hours: two hours without one, held for
24, so a new job with no history also gets a full day before it counts as stale; this also
catches a scheduler that never fires). On either, read the execution:

```sh
gcloud run jobs executions list --job ge-dev-db-dump --region us-east1 --limit 5
gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="ge-dev-db-dump"' --limit 50 --freshness 2d
```

The `ge-db-dump:` line says which check failed. When the dump nears 1 GB, raise the job's
2 GiB memory in `db_dumps.tf`: Cloud Run keeps `/tmp` in memory.

## Turn it on

1. Build and push the image from a clean `main` on beast:
   `uv run python scripts/build_hosted_image.py db-dump` prints `pushed .../db-dump@sha256:...`.
   It builds on the control-plane image's base mirrored in Artifact Registry, with the PGDG
   `postgresql-client-18` pinned in the Dockerfile to the server's minor.
2. With `alert_email` set as above, `mise run control-plane:tf:plan`, check it adds the bucket,
   the dump account, the SQL user and the IAM bindings, then apply. The scheduler's account
   arrives with the job in step 4.
3. Grant the dump user as the migrator: open the migrator connection as in section 2 of the
   [cutover runbook](cloud-sql-database-cutover.md) (`control-plane:db:prepare`, impersonate
   the migrator, `control-plane:db:proxy`), then in another terminal:

   ```sh
   eval "$(GE_DB_ENV_MODE=migrator mise run control-plane:db:env)"
   psql "$TARGET_DATABASE_URL" -v database_name=ge \
     -v dump_user=ge-dev-db-dump@general-envs-poc-20260824.iam \
     -v migrator_user=ge-dev-migrator@general-envs-poc-20260824.iam \
     -f infra/control-plane/scripts/grant_db_dump.sql
   ```
4. Set `db_dump_image` to the pushed digest in `dev.auto.tfvars`, plan and apply: the job, its
   scheduler account and schedule, and both alerts appear.
5. Run it once and check the result:
   `gcloud run jobs execute ge-dev-db-dump --region us-east1 --wait`, then
   `gcloud storage ls -l gs://general-envs-poc-20260824-db-dumps/ge/**`.
6. Prove the alert reaches you: execute once with
   `--update-env-vars GE_DB_DUMP_MIN_TABLES=100000` (it fails and uploads nothing), wait for the
   email, then run step 5 again. `--update-env-vars` on `execute` affects that execution only.

## Restore a dump

Restore into a new local `ge_test_*` database, never into Cloud SQL directly;
`restore.sh` refuses any other name, and any server but this machine's:

```sh
mkdir -p "$HOME/Backups/ge-db-dumps"
chmod 700 "$HOME/Backups/ge-db-dumps"
gcloud storage cp "gs://$(terraform -chdir=infra/control-plane/dev output -raw db_dump_bucket)/ge/2026/10/<name>.dump" "$HOME/Backups/ge-db-dumps/"
chmod 600 "$HOME/Backups/ge-db-dumps/<name>.dump"
mise run db-dumps:restore "$HOME/Backups/ge-db-dumps/<name>.dump" ge_test_restore
```

It prints the restored database's Alembic head. That head must equal the manifest's `alembic_head`. Reading an ARCHIVE object costs a small
per-GB fee. Putting a restored copy back into production is a cutover, done with the
[cutover runbook](cloud-sql-database-cutover.md)'s fences and verification.

## Copy dumps to the Mac

`mise run db-dumps:pull-install` installs a launchd agent that runs `infra/db-dumps/pull.sh`
daily at 08:00 local time (or on wake, if the Mac slept through it) with your own `gcloud`
login. It copies every dump and manifest the destination does not have yet, keeping the
bucket's `ge/YYYY/MM/` layout, and never deletes or replaces a local or remote copy.

- The destination is `GE_DB_DUMP_DEST`, default `~/Backups/ge-db-dumps` (created at install).
  For an external drive, install with `GE_DB_DUMP_DEST=/Volumes/<drive>/ge-db-dumps`; that
  folder is never created by the agent, so while the drive is unmounted each run logs
  `destination ... is missing` and exits 1 without writing to the boot disk.
- Log: `~/Library/Logs/ge-db-dumps-pull.log`. Run it by hand with `mise run db-dumps:pull`.
- The installer copies the script to `~/Library/Application Support/ge-db-dumps/`, so a branch
  switch in the checkout does not change what runs; rerun the install after `pull.sh` changes.
- Remove it with `launchctl bootout gui/$(id -u)/com.general-environments.ge-db-dumps-pull`.

## Cost

About 50 MB a night today, growing with the database (roughly 5.5 MB a day of database, so
~380 MB a night in a year, an estimate). In ARCHIVE that stays under a dollar for the first
year; the nightly job fits Cloud Run's and Cloud Scheduler's free tiers (list prices, not
checked against a bill).
