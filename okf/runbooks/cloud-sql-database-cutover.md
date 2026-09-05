---
type: runbook
title: "Runbook: GE Development Database Cloud SQL Cutover"
description: "Provision, rehearse, execute, verify, and roll back the offline transfer from the local GE PostgreSQL database to its dedicated Cloud SQL instance."
resource: "infra/control-plane/scripts/migrate_ge_database.sh"
tags:
  - runbook
  - gcp
  - cloud-sql
  - database
  - migration
  - rollback
timestamp: "2026-09-04T00:00:00Z"
status: draft
sources:
  - resource: "infra/control-plane/README.md"
  - resource: "infra/control-plane/scripts/verify_database_copy.sh"
  - resource: "infra/control-plane/scripts/restore_database_snapshot.sh"
covers:
  - "infra/control-plane/scripts/**"
  - "infra/control-plane/dev/**"
verified:
  by: "terraform/1.16.0, PostgreSQL 18 clients, and shell guard tests"
  at: "2026-09-04T18:20:00Z"
  method: "mocked Terraform plan plus disposable PostgreSQL 18 copy, least-privilege, verification, and rollback test"
  status: pass
stale_after: "2026-10-04T00:00:00Z"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/architectures/security-threat-model.md"
depends_on:
  - "okf/architectures/gcp-control-plane.md"
implements: []
supersedes: []
---

# Runbook: GE Development Database Cloud SQL Cutover

## Deployment status and agent handoff — 2026-09-05

PR #228 is merged. Terraform created all 15 planned resources and the
post-apply plan reported no changes. The dedicated instance
`general-envs-poc-20260824:us-east1:ge-dev-pg` is RUNNABLE. Live preflight
authenticated as the migrator through a private proxy socket, confirmed the
`ge` database has zero public tables, and read its libc `en_US.UTF8` locale.
Data transfer and application switching have **not** happened yet.

The local source `ge` is approximately 181 MB at revision `164a1b2c3d4e`.
Preflight found 14 other connections, including two from `100.98.129.17`;
the final transfer must wait until their owners have paused source writers.

Relay this to every agent using the shared application database:

> Cloud SQL migration is being prepared. Pause dataset ingestion, API,
> worker, orchestrator, and any scripts that write to the shared local `ge`
> database; close their database connections and confirm they are paused.
> Do not restart those writers or change their database URL until the
> migration controller announces that copy verification and API checks pass.
> Work using separate disposable test databases can continue. After cutover,
> use the runtime IAM identity and the Cloud SQL connection instructions in
> section 5 of this runbook. Never use the shared cloud database for tests
> that drop schemas or tables.

Each machine needs its own authenticated proxy and local socket path; do not
copy another machine's socket URL. Dataset ingestion that requires DDL needs
explicit coordination with the migration controller; runtime credentials
receive DML privileges only. Keep the local source for rollback, and do not
resume local ingestion after cloud writes begin.

## Transfer boundary

This procedure moves only GE control-plane PostgreSQL data. It never targets
the LiteLLM database and never moves CAS/GCS artifacts. Provisioning and data
cutover are separate confirmations; neither happens during CI or a repository
pull.

The first transfer is offline. Stop every writer, retain the local source, and
admit no Cloud SQL writer until verification passes. A rollback after target
writes begin requires reconciliation; never point back to the stale source and
discard accepted Cloud SQL writes.

## 1. Prepare and review the infrastructure

Start from a clean, current `main`. Initialize state, validate the module, and
save a plan:

```sh
mise run control-plane:tf:init
mise run control-plane:tf:validate
mise run control-plane:tf:plan
terraform -chdir=infra/control-plane/dev show ge-dev.tfplan
```

Before any cloud operation, run `mise run control-plane:db:test-transfer` to
exercise the full path against disposable PostgreSQL 18 databases.

The reviewed plan must create `ge-dev-pg`, separate runtime/migrator service
accounts, and narrowly scoped Token Creator bindings for the declared operator
on those two accounts. It must not reference `ge-litellm-poc-pg`, contain a
database password, disable either deletion-protection control, or move the
backend from `control-plane/dev`.

Deletion protection covers both the Cloud SQL instance and the separately
managed `ge` database resource. Any intentional replacement requires an
explicit reviewed code change before Terraform can destroy either boundary.

Apply only the reviewed saved plan:

```sh
export GE_CONTROL_PLANE_APPLY_CONFIRM=create-ge-dev-pg
mise run control-plane:tf:apply
terraform -chdir=infra/control-plane/dev plan -detailed-exitcode
```

An empty follow-up plan exits zero. Exit two means drift remains and blocks the
cutover. Before changing ADC away from the Terraform operator, resolve the
non-secret target identity into a private generated file:

```sh
mise run control-plane:db:prepare
# shellcheck disable=SC1091
source infra/control-plane/dev/.terraform/ge-cloud-sql-target.env
```

## 2. Open the migrator connection

Authenticate as the migrator service account, then start the pinned proxy in a
dedicated terminal:

```sh
gcloud auth application-default login \
  --impersonate-service-account="${GE_DB_MIGRATOR_SERVICE_ACCOUNT}"
mise run control-plane:db:proxy
```

The proxy reads only the prepared output and never asks the least-privileged
database account to read the Terraform GCS backend. It listens on a private,
mode-700 per-user Unix-socket directory rather than a shared TCP loopback port.

In the cutover terminal, generate and review the IAM usernames and connection
strings. Supply a password-free PostgreSQL URI from the operator environment.
Use peer/IAM authentication where possible; otherwise point `PGPASSFILE` at a
regular mode-600 file owned by the operator and stored outside the repository.
The migration rejects an embedded URL password so it cannot appear in the
long-running `pg_dump` process arguments:

```sh
mise run control-plane:db:env
eval "$(mise run control-plane:db:env)"
export SOURCE_DATABASE_URL
export GE_DB_CUTOVER_ARTIFACT_ROOT='/absolute/path/on/encrypted-storage'
export GE_DB_ARTIFACT_ROOT_CONFIRMED_ENCRYPTED=1
```

Do not paste credentials into the repository. The generated URLs contain IAM
usernames, the private socket path, and no static password. `pg_dump` and
`pg_restore` must match target major 18, and the source cannot be newer than
the target.

## 3. Rehearse before the quiet window

Run the complete transfer once before Cloud SQL has live writers. Stop the API,
all workers, and the orchestrator, then confirm PostgreSQL reports no other
source sessions:

```sql
SELECT pid, application_name, client_addr, state
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid();
```

Run the guarded transfer; its protected artifacts are retained by default:

```sh
export GE_DB_CUTOVER_CONFIRM=replace-ge-dev-target
mise run control-plane:db:cutover
mise run control-plane:db:verify
```

Record elapsed time, source size, Alembic revision, verified table count, and
the protected artifact directory in Ticket 173. Do not commit either dump.
Resume the local stack against the local database after rehearsal; the final
cutover repeats the transfer to capture newer local writes.

## 4. Execute the final cutover

Announce the quiet window and stop every source writer. Confirm the source is at
the repository's single Alembic head and has no other sessions. Then run:

```sh
export GE_DB_CUTOVER_CONFIRM=replace-ge-dev-target
mise run control-plane:db:cutover
```

The command verifies that the live proxy PID, private socket, and full instance
connection name match the committed
`general-envs-poc-20260824:us-east1:ge-dev-pg` boundary, that the database session uses the migrator
identity, that the migrator inherits ownership of both the `ge` database and
its `public` schema, and that source and target have different physical
database identities. The data directory and database OID comparison remains
correct across Unix sockets, TCP, and alternate listeners. It also compares
normalized collation, character classification, locale provider, and provider
locale before any destructive work. Cloud SQL API-created databases are owned
by `cloudsqlsuperuser`; the migrator is the only application identity assigned
that role. The script blocks ordinary source connections and defaults
transactions read-only; the privileged offline dump identity is the only
connection-class exception. It fences target runtime connections before the
rollback snapshot, replaces the target public schema, restores in one
transaction, applies Alembic, invokes the reusable verifier while runtime
access remains fenced, and grants the runtime identity only after verification.
The exit trap restores the source's prior connection limit and
read-only setting on success or failure. Both dumps and the prior fence values
are retained on any failure.

If the cutover process is forcibly killed after fencing and cannot run its exit
trap, keep every source service stopped. Read `source-fence.env` from the
retained protected artifact directory and restore its recorded connection
limit after releasing the read-only default:

```sh
set -euo pipefail
source_fence_record="/protected/path/ge-cloud-sql-cutover.XXXXXX/source-fence.env"
# The record is generated by the cutover script with shell-safe values.
# shellcheck disable=SC1090
source "${source_fence_record}"
[[ "${SOURCE_CONNECTION_LIMIT}" =~ ^-?[0-9]+$ ]]

PGOPTIONS='-c default_transaction_read_only=off' \
  psql "${SOURCE_DATABASE_URL}" -X -v ON_ERROR_STOP=1 \
    -v recorded_database="${SOURCE_DATABASE}" \
    -v source_connection_limit="${SOURCE_CONNECTION_LIMIT}" \
    -v source_read_only_setting="${SOURCE_DEFAULT_TRANSACTION_READ_ONLY}" <<'SQL'
SELECT current_database() = :'recorded_database' AS expected_database \gset
\if :expected_database
\else
  \echo 'refusing recovery: connected database does not match source-fence.env'
  \quit 2
\endif
SELECT CASE
  WHEN :'source_read_only_setting' = 'unset'
    THEN format('ALTER DATABASE %I RESET default_transaction_read_only', current_database())
  ELSE format(
    'ALTER DATABASE %I SET default_transaction_read_only = %L',
    current_database(),
    :'source_read_only_setting'
  )
END \gexec
SELECT format(
  'ALTER DATABASE %I CONNECTION LIMIT %s',
  current_database(),
  :'source_connection_limit'
) \gexec
SQL
```

Stop if the connected database does not equal `SOURCE_DATABASE` in the record.
Confirm both restored settings before restarting a source writer.

## 5. Switch to the runtime identity

Stop the migrator proxy. Authenticate as the runtime service account and start
a new proxy session. Generate only the runtime environment and use its
`GE_API_DATABASE_URL` for the API, worker, and orchestrator:

```sh
gcloud auth application-default login \
  --impersonate-service-account="${GE_DB_RUNTIME_SERVICE_ACCOUNT}"
mise run control-plane:db:proxy
eval "$(GE_DB_ENV_MODE=runtime mise run control-plane:db:env)"
```

Start the API first. Verify health/readiness, open the benchmark and run views,
and confirm known pre-cutover records are present. Start the orchestrator and
workers only after reads pass. Submit one reversible smoke run and verify its
state is visible from a fresh API read.

## 6. Rollback

Before Cloud SQL writers are admitted, the safest rollback is to stop the new
stack and restore every service's original local `GE_API_DATABASE_URL`. The
transfer changes no source data; it only holds and then removes the temporary
database-wide read-only default used as the write fence.

To restore the pre-cutover Cloud SQL contents, keep all target clients stopped
and use the artifact path printed by the failed cutover:

```sh
export GE_DB_ROLLBACK_DUMP=/protected/path/target-before.dump
export GE_DB_ROLLBACK_CONFIRM=restore-ge-dev-target
mise run control-plane:db:rollback
```

After any Cloud SQL write is accepted, freeze both databases and export the
target before deciding a recovery direction. Do not use the rollback command
or reactivate the local database until those writes are reconciled.

## Evidence to retain

- reviewed plan and zero-drift follow-up result;
- instance connection name, tier, disk, backup/PITR, and deletion protection;
- source size and Alembic revision;
- rehearsal and final durations;
- verifier output for table counts/content, sequences, constraints, indexes,
  and revision;
- API readiness plus one read and one reversible write smoke result;
- rollback artifact location and deletion date.

Record summaries in Ticket 173. `GE_DB_CUTOVER_ARTIFACT_ROOT` must identify an
explicit absolute directory on encrypted, non-repository storage; the cutover
refuses an implicit `/tmp` location and any path resolving inside the checkout.
Store dumps and raw logs there and delete them after the rollback window. A
verified rehearsal may set `DELETE_CUTOVER_DUMPS_AFTER_SUCCESS=1` when no
rollback artifact needs to survive.
