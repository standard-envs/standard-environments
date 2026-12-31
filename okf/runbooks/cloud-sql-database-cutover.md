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
timestamp: "2026-10-12T02:10:00Z"
status: draft
sources:
  - resource: "infra/control-plane/README.md"
  - resource: "infra/control-plane/scripts/verify_database_copy.sh"
  - resource: "infra/control-plane/scripts/restore_database_snapshot.sh"
covers:
  - "infra/control-plane/scripts/**"
  - "services/api/src/ge_api/db/cloud_sql.py"
  - "infra/control-plane/dev/**"
verified:
  by: "claude/deploy-plugin-job"
  at: "2026-10-12T11:30:00Z"
  details: "Attestation only (deployer reads VM metadata, 2026-10-12): deployer.tf adds compute.instances.get to the deployer's role; no step here names the deployer's VM rights. Earlier: Attestation only (deployer image read, 2026-10-12): plugin_run.tf adds the deployer's reader grant on the ge repository; no step here names plugin_run.tf or the deployer's image rights. Earlier: Attestation only (plugin-run job, 2026-10-11): plugin_run.tf and its test add a Cloud Run job, its account and IAM to the dev root, and outputs.tf one output; no step here names them. Earlier: Developer onboarding, review round 1 (2026-10-06): the local-restarts section says whose checkout uses which identity: the owner's the runtime account from step 5, a contributor's the developer identity, and why. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): the local-restarts section names an approved IAM user instead of the runtime one, says what an empty GE_API_CLOUD_SQL_IMPERSONATE does, that contributors use a separate developer identity, and links CONTRIBUTING.md; the check before resuming writers is an authenticated dataset read. Earlier: No OS temp folder in tooling (2026-10-05): the Cloud SQL paragraph says where the copy check keeps its listings and where the migrator proxy's socket folder is. Earlier: Renewal (2026-10-04): the note passed its stale date; the whole body was re-read and two sentences corrected: deploy.env carries GE_CLOUD_SQL_INSTANCE, which compose.yaml maps to GE_API_CLOUD_SQL_INSTANCE; and the cutover has no default artifact root (it does not single out /tmp). stale_after moves 30 days, the window it had. Earlier: OKF sweep (2026-10-02): section 5 and the handoff text now describe the in-process Cloud SQL connection (three .env values) for the API, worker, orchestrator and main VM; the migrator proxy stays for operator migrations; the 2026-09-05 results are unchanged."
  method: "Searched the body for deployer, guest and metadata: none names the deployer's rights. Earlier: Searched the body for plugin, artifactregistry and deployer: none appears. Earlier: Searched the body for plugin, Cloud Run, deployer and output: only two output matches, the proxy's prepared output and the verifier's output, neither about this root's resources. Earlier: Developer onboarding, review round 1 (2026-10-06): read step 5 and the local-restarts section together against .env.local.example (the Shared block names the runtime account, the Developer block a developer identity) and infra/control-plane/dev/main_vm.tf (the runtime account's secret grants). Earlier: Developer onboarding recovered from PR 604 (2026-10-06): read the local-restarts section against services/api/src/ge_api/db/cloud_sql.py (an empty impersonate uses the gcloud login unchanged), .env.local.example's three blocks and CONTRIBUTING.md. The rest of the body was not re-read. Earlier: No OS temp folder in tooling (2026-10-05): read against verify_database_copy.sh (GE_DB_VERIFY_SCRATCH_ROOT, logs/db-verify), migrate_ge_database.sh (passes its cutover folder) and mise.toml control-plane:db:proxy; test_database_transfer_integration.sh passes with an unwritable TMPDIR and failed on the old script; test_migrate_ge_database.sh passes. Earlier: Renewal (2026-10-04): read sections 1 to 6 against mise.toml (all eleven control-plane tasks exist), infra/control-plane/scripts/migrate_ge_database.sh (password-free URL check, pg_dump and pg_restore major match, source not newer than target, single Alembic head, artifact root rules), print_database_env.sh, infra/main-vm/compose.yaml and ge-release.sh, .env.local.example, and services/api settings.py and db/session.py (cloud_sql_instance, cloud_sql_impersonate, DatabaseNotConfigured). A review found that first pass had skipped the two scripts named in sources; they were then read: sections 3, 4 and 6 against verify_database_copy.sh (per-table count and content fingerprint, sequence positions, Alembic revision, invalid or unready indexes, unvalidated constraints), restore_database_snapshot.sh (confirmation value, target and user checks, runtime fence, atomic restore, index check, runtime grants) and database_target.sh (proxy PID, socket and instance match, distinct physical databases, locale identity, ownership). The 2026-09-05 deployment status, the artifact paths on the migration Mac and the unchecked rollout items are a dated record and were not re-run; no cutover or rollback command was executed. Earlier: OKF sweep (2026-10-02): read the handoff checklist, section 5 and Local restarts against services/api/src/ge_api/db/cloud_sql.py, .env.local.example, infra/main-vm/compose.yaml, mise.toml db:proxy and db:env tasks and infra/control-plane/scripts/print_database_env.sh. Earlier: Terraform through mise (2026-10-02): the two bare terraform lines in steps 1 and 2 now start with mise exec --; rg '^terraform ' finds none; read against mise.toml [tools] and the control-plane:tf tasks. Earlier: Terraform 1.16.4 pin (2026-10-01): one sentence on the core pin, read against the required_version lines, mise.toml, mise.lock and the Makefile. Earlier: In-process Cloud SQL (2026-09-30): section 5's local-restart text now says local services connect through the Cloud SQL Python Connector from three .env values (GE_API_DATABASE_URL naming the IAM user and database, GE_API_CLOUD_SQL_INSTANCE, GE_API_CLOUD_SQL_IMPERSONATE) with no proxy, socket or /tmp path; the rollout item for proxy supervision is marked moot; covers gains db/cloud_sql.py; re-read against cloud_sql.py, db/session.py get_engine and settings.py; a live in-process read returned alembic 30b1c2d3e4f5 as ge-dev-runtime. Earlier: Cutover (2026-09-29): dev.auto.tfvars gained main_vm_enabled = true; the Cloud SQL rows (tier, disk, backups, collation) are unchanged, re-read against the tfvars diff and a no-change plan. Earlier: Invite friends (2026-09-25): re-read section 5 against hosted_vm.tf and infra/hosted-vm/compose.yaml. Earlier: 2026-09-20 (PR 444, Devin): the local-restart section still said a missing override selects local PostgreSQL; it now says the application refuses; re-read against settings.py and db/session.py. Earlier: Existing-storage compatibility: 213 focused API tests passed, including default-store imports, legacy namespace-free replay, original retention and unchanged display filtering. No cloud deployment, infrastructure apply or database migration performed. Prior attestation: mocked Terraform plan plus disposable PostgreSQL 18 copy, least-privilege, verification, and rollback test"
  status: pass
stale_after: "2027-01-01T00:00:00Z"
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

Status on 2026-11-02: the service rollout this section tracks is finished. Production's
API and workers run on the main VM against Cloud SQL (`GE_API_CLOUD_SQL_INSTANCE` in
`infra/main-vm/compose.yaml`, [main VM runbook](main-vm.md)) since 2026-09-29, and local
checkouts connect in-process (section 5). The rest of this section is the 2026-09-05
record and its checklist, kept as written.

PR #228 is merged. Terraform created all 15 planned resources and the
post-apply plan reported no changes. The dedicated instance
`general-envs-poc-20260824:us-east1:ge-dev-pg` is RUNNABLE. The offline data
transfer completed after the operator authorized closing 14 idle source
connections. Verification matched 105 public tables, their content fingerprints,
sequences, constraints, indexes, and Alembic revision `164a1b2c3d4e`. The copied
database contains 63,572 tasks and 428 trials.

**Data migration is complete; service rollout is not.** A runtime-IAM SQL read
and rolled-back update passed. The temporary API at `http://127.0.0.1:8031`
reports database and object-storage readiness and returns real datasets.
Main's API on `8001` was subsequently restarted with the runtime connection in
the root's uncommitted `.env`. Readiness and a real dataset read both pass there.
The worktree APIs on `8010` and `8020` have not been changed by this cutover;
their last checks reported database errors against the fenced local source.
Do not interpret healthy APIs as proof that workers or remote ingestion switched.

The local source is retained with `CONNECTION LIMIT 0` and its read-only default
off. This blocks ordinary reconnecting clients, not superusers; operators must
not write to it. Keep the fence until an explicitly coordinated rollback.

Protected operator artifacts on the migration Mac:

- `/Users/djb/ge-cloud-sql-migration-20260905/ge-cloud-sql-cutover.4o8VMx/`:
  source and pre-transfer target dumps plus the source-fence record.
- `/Users/djb/ge-cloud-sql-migration-20260905/pre-cutover-source-state.txt`:
  original source settings before the operator's connection fence.
- `/Users/djb/ge-cloud-sql-migration-20260905/runtime.env`:
  runtime connection environment for this Mac only. Its temporary Unix socket
  requires the currently running runtime proxy; it is not a persistent deployment.

Remaining rollout checklist:

- [x] Switch main's API on `8001`; verify readiness and real dataset reads.
- [ ] Verify the browser frontend against main's API.
- [ ] Coordinate restart of each worktree API with its owning agent.
- [ ] Switch orchestrator and workers; verify their database connectivity before
      resuming queued work.
- [ ] Give remote ingestion agents their own in-process Cloud SQL settings
      (section 5) and confirm their reads before resuming writes.
- [ ] Verify one end-to-end smoke run. (Proxy supervision is moot for local
      services since 2026-09-30: they connect in-process, section 5.)

Relay this to every agent using the shared application database:

> The Cloud SQL copy is verified. Keep old local-database writers paused.
> Coordinate switching each API, worker, orchestrator, and ingestion process
> to the runtime Cloud SQL identity; verify connectivity before resuming it.
> Do not restart a writer with its old local database URL.
> Work using separate disposable test databases can continue. After cutover,
> use the runtime IAM identity and the Cloud SQL connection instructions in
> section 5 of this runbook. Never use the shared cloud database for tests
> that drop schemas or tables.

Each machine needs its own `.env` with the three Cloud SQL values from section 5
and its own gcloud login; do not copy another machine's `.env`. Dataset ingestion that requires DDL needs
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

Start from a clean, current `main`. Terraform core is pinned at exactly 1.16.4 (`required_version`), installed from `mise.lock`; `make` and `mise run` use that binary, never PATH's. Initialize state, validate the module, and
save a plan:

```sh
mise run control-plane:tf:init
mise run control-plane:tf:validate
mise run control-plane:tf:plan
mise exec -- terraform -chdir=infra/control-plane/dev show ge-dev.tfplan
```

The reviewed plan must create `ge-dev-pg`, separate runtime/migrator service
accounts, and narrowly scoped Token Creator bindings for the declared operator
on those two accounts. It must not reference `ge-litellm-poc-pg`, contain a
database password, disable either deletion-protection control, or move the
backend from `control-plane/dev`.

Deletion protection covers both the Cloud SQL instance and the separately
managed `ge` database resource. Any intentional replacement requires an
explicit reviewed code change before Terraform can destroy either boundary.

Apply only the reviewed saved plan. This hand apply is for this one-time creation alone:
since 2026-11-30 Deploy's `terraform` job applies `infra/control-plane/dev` on every release (on every merge until ADR-0028).

```sh
export GE_CONTROL_PLANE_APPLY_CONFIRM=create-ge-dev-pg
mise run control-plane:tf:apply
set -a; . ./.env; set +a   # the owner's TF_VAR_* identities, from the root .env
mise exec -- terraform -chdir=infra/control-plane/dev plan -detailed-exitcode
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
strings. Supply a password-free PostgreSQL URI for the local source from the
operator environment. The URI check does not enforce TLS on the source connection.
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

Put the source host and any nondefault port in `SOURCE_DATABASE_URL`. Cutover, verification
and rollback clear `PGHOSTADDR`, `PGSERVICE`, `PGSERVICEFILE` and `PGPORT` before connecting.
Evaluating the output of `control-plane:db:env` clears them in the calling shell too, in
all three modes (`all`, `migrator` and `runtime`). `PGPASSFILE` stays in effect.

Do not paste credentials into the repository. The generated URLs contain IAM
usernames, the private socket path, and no static password. `pg_dump` and
`pg_restore` must match target major 18, and the source cannot be newer than
the target. The locale check reads `pg_database.datlocprovider`, available from
PostgreSQL 15. Use the same source versions for standalone verification, which
skips that check. Servers before 12 can render identical floats differently.
Each row's fingerprint hashes its text converted to UTF-8, and both the
table-fingerprint and sequence-state sessions set `client_encoding` to `UTF8`, so
non-ASCII table names, sequence names, and row text in an encoding PostgreSQL
converts, such as LATIN1, match a correctly converted UTF-8 copy. A SQL_ASCII
source is not converted: rows stored as valid UTF-8 still match, and any other
byte sequence stops verification with an encoding error.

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

During cutover and rollback, expect PostgreSQL to warn that a transaction is
already in progress. The script opens it before dropping the schema. The second
`BEGIN` from `pg_restore --single-transaction` leaves it open until the restore
commits, including any large objects and subsequent indexes.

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

The main VM runs as this runtime account and opens Cloud SQL in-process from `GE_CLOUD_SQL_INSTANCE` in `deploy.env`, which `compose.yaml` passes to the services as `GE_API_CLOUD_SQL_INSTANCE`, with no proxy or socket ([main VM](main-vm.md)); `dev.auto.tfvars` has set `main_vm_enabled = true` since 2026-09-29.

Stop the migrator proxy: only operator migrations (steps 1 to 4) use it. The API,
worker, and orchestrator connect in-process. Log in with
`gcloud auth application-default login`, then put these three values in the
checkout's `.env` (`.env.local.example` shows them):

```sh
GE_API_DATABASE_URL=postgresql+asyncpg://<runtime-iam-user>@/ge
GE_API_CLOUD_SQL_INSTANCE=<project>:<region>:<instance>
GE_API_CLOUD_SQL_IMPERSONATE=<the runtime service account, GE_DB_RUNTIME_SERVICE_ACCOUNT>
```

`GE_DB_ENV_MODE=runtime mise run control-plane:db:env` still prints a socket-style
`GE_API_DATABASE_URL` for the retired proxy path; do not use it for these processes.

Start the API first. Verify health/readiness, open the benchmark and run views,
and confirm known pre-cutover records are present. Start the orchestrator and
workers only after reads pass. Submit one reversible smoke run and verify its
state is visible from a fresh API read.

### Local restarts after cutover

`mise run dev` reads the repository root `.env` through application settings.
A git pull does not configure a database connection, and there is no default
one: without `GE_API_DATABASE_URL` the first thing that needs the database raises
`DatabaseNotConfigured` (the engine, the share listener, Alembic, the migration
scripts), so a checkout with no `.env` fails at once. Until 2026-09-20 it defaulted
to local PostgreSQL and quietly ran against the pre-cutover copy, which is renamed
`ge_retired_20260904` on the dev host. Set the three values in each
checkout's private `.env`, or export them in the launching terminal: the owner's checkouts
use the runtime identity from the step above, and a contributor's checkout uses the
developer identity from [Contributing](../../CONTRIBUTING.md#3-configure-the-backend), never the runtime one. An exported shell value takes precedence over `.env`.
Never commit runtime environment files or copy another machine's `.env`.

Since 2026-09-30 a local API, worker or orchestrator needs no proxy: with
`GE_API_CLOUD_SQL_INSTANCE` set, `ge_api.db.session.get_engine` opens Cloud SQL
itself through the Cloud SQL Python Connector (`ge_api/db/cloud_sql.py`), logging
in as the IAM user and database `GE_API_DATABASE_URL` names
(`postgresql+asyncpg://<approved-iam-user>@/ge`, no host) and acting as
`GE_API_CLOUD_SQL_IMPERSONATE` through the gcloud Application Default Credentials.
Since 2026-11-17 `CloudSqlCreator` fetches those tokens in a thread and gives the connector
only copies, so a token refresh never blocks the event loop
([GCP control plane](../architectures/gcp-control-plane.md)).
All three values live in the checkout's `.env` (`.env.local.example`); nothing sits
in `/tmp` or outside the repository, and a reboot needs no restart step. The offline
copy check (`verify_database_copy.sh`) keeps its table listings in the cutover's protected
folder, or in `logs/db-verify/` for a standalone run, and removes them on exit; the
migrator proxy's socket folder defaults to `~/.cache/ge-cloud-sql-<uid>`, and the proxy task
refuses to start when the socket path would pass libpq's 103 bytes, naming
`GE_CLOUD_SQL_PROXY_SOCKET_ROOT`. The main VM
sets the same instance variable in `infra/main-vm/compose.yaml`, so it has no proxy
either. An unset instance uses the URL as written. An empty
`GE_API_CLOUD_SQL_IMPERSONATE` uses the gcloud login as it is, which is the setting
when that login already acts as the chosen identity. The hosted runtime account can
also read the control-plane, tunnel, runner-trust and Temporal secrets, which is why a
contributor gets a separately provisioned developer identity instead;
[Contributing](../../CONTRIBUTING.md) covers it with the GCS, KMS and WorkOS
setup, which database impersonation does not authenticate.

`get_engine`, `CloudSqlCreator` and `connect_one` leave `plan_cache_mode` at the
server default, `auto`; `connect_one` still passes any caller-supplied server settings
through unchanged. API, worker, orchestrator, lease and LISTEN connections can reuse
generic prepared plans. A rollback or pool checkout does not force custom planning.

Three statements and one group of reads pin their plan through `plan_as`
(`ge_api/db/plan_mode.py`).
It reads the prior mode, changes it with transaction-local `set_config` and
restores that exact mode before the next statement. The pinned statements are:

- the campaign comparison's aggregate `means` SELECT (`force_custom_plan`, both
  campaign kinds, `services/campaign_comparison.py`);
- the graded-count statement of `task_graded_counts` (`force_custom_plan`; production
  1,687 ms generic against 1,035 ms custom; read by the benchmark members list, dataset
  reads and catalog search);
- the by-tasks page statement `_graded_page` (`force_generic_plan`; production 3,411 ms
  custom against 130 ms generic; its custom plan read 1.4M buffers for 330 task ids on
  a local seed, 2026-11-17);
- the reads that ask `job_readable_to` or `job_detail_granted_to`, and the jobs history of analyses
  (`force_generic_plan`, set once in `viewer_rows`, `services/run_group_visibility.py`, 2026-12-24;
  the list of them, with job checks that do not use it, is in
  [run submission](../architectures/run-submission.md)). Locally, with 43,044 jobs and JIT on, the
  two such reads of `GET /trials` took a non-admin 410 to 740 ms together for 50 jobs on a
  connection's first five runs under `auto`, and 20 to 46 ms pinned. Production is not measured.

`compute_family` no longer pins a jobs SELECT. One family read returns the trials, the
eligible and ungraded round rows (one lineage, not two) and any job that has no trial.
Eligibility is the old flag computed from the status, purge time, `n_total_trials` and
counted trials that read already loaded, so there is no bound-job-id statement left to pin.

Each pin costs two statements. The comparison also uses a savepoint, so a failed
SELECT rolls it back and restores the mode without ending the caller's transaction. The pins keep each query's cheaper plan and remove the global
override. The comparison's pin
does not implement the pending join rewrite, and none of the pins establishes a
production latency improvement beyond the figures above. `SHOW plan_cache_mode` outside
a pinned statement reads the prior mode. To revert, execute the statement directly
without `plan_as` and deploy.

The protected `runtime.env` listed above names the retired 2026-09-05 socket; use
the three `.env` values instead, then `mise run dev` starts main on `8001`.
Verify `/health/ready` and an authenticated dataset read before resuming writers.
The retained local source is `ge_retired_20260904` since 2026-09-20. A URL that
still names local `ge` is a configuration error and fails with `database "ge" does
not exist`; `TooManyConnectionsError` against `ge_retired_20260904` is the
intentional `CONNECTION LIMIT 0` fence, not a pool leak. Confirm the connected
database; do not raise the old database's connection limit, or rename it back, to
make an old service start.

## 6. Rollback

Before Cloud SQL writers are admitted, stop the new stack and restore both
source-fence settings (`CONNECTION LIMIT` and `default_transaction_read_only`)
to their recorded pre-cutover values. Verify those settings before restoring
services' local `GE_API_DATABASE_URL` and restarting local writers.

For the 2026-09-05 cutover, the operator fenced connections before invoking the
transfer script: use `pre-cutover-source-state.txt` for the original limit
`-1` and read-only default `off`. The script's `source-fence.env` records its
entry limit `0`; restoring that file alone intentionally leaves ordinary
local clients blocked. Source data was retained, but changing URLs alone does
not remove the operator fence. After any accepted cloud write, follow the
reconciliation requirement below before reopening the source.

To restore the pre-cutover Cloud SQL contents, keep all target clients stopped,
including any contributor's local backend (the fence revokes only `PUBLIC` and the
runtime login), and use the artifact path printed by the failed cutover:

```sh
export GE_DB_ROLLBACK_DUMP=/protected/path/target-before.dump
export GE_DB_ROLLBACK_CONFIRM=restore-ge-dev-target
mise run control-plane:db:rollback
```

The rollback reapplies grants only for the runtime login, so afterwards run `grant_developer.sql`
as the migrator once per contributor, with `developer_user` set to that contributor's database user.
For a database with the ranked tables and builder login, reapply the
[search job grants](main-vm.md#search-v2-build-job) before the next build.

After any Cloud SQL write is accepted, freeze both databases and export the
target before deciding a recovery direction. Do not use the rollback command
or reactivate the local database until those writes are reconciled.

For a point-in-time restore or rollback, retain the complete current
`session_revocations` set before replacing data. Before restarting any clients,
including Zero and local contributor backends, follow the
[session revocation recovery procedure](cloud-sql-clone-drill.md#reconcile-session-revocations-before-a-recovered-app-accepts-traffic-sta-359).
The restored schema must have the timestamp migration before replay. Reapply
all known denials using the existing composite key, then reconcile WorkOS from the
restored cursor; do not replace the cursor or remove a denial. Keep services
stopped if any authority is missing or feed coverage is unverified.
Before a worker starts on the recovered database, do the vault check in
[worker-loop.md](worker-loop.md#start-and-inspect): the start deletes the secrets its rows do not name.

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
has no default location (it refuses when the variable is unset) and refuses any
path resolving inside the checkout.
Store dumps and raw logs there and delete them after the rollback window. A
verified rehearsal may set `DELETE_CUTOVER_DUMPS_AFTER_SUCCESS=1` when no
rollback artifact needs to survive.


## Retained CLI evidence storage

Retained CLI originals use the existing configured object storage by default.
An optional `GE_API_PROTECTED_EVIDENCE_STORAGE__*` override can select an existing
store. No additional bucket or database migration is required. Worker storage
permissions do not establish agent access: sandbox mounts, injected credentials,
and task configuration determine what an agent receives.
