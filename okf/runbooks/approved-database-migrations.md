---
type: runbook
title: "Runbook: Cloud SQL Migrations on Release and on the Hourly Tick"
description: "Migrate the GE database for a published release whose commit's migrations, schema revision or Zero publication changed since the last applied run (or while no migration run has succeeded yet, or the newest one did not), for the hourly tick, or on an owner dispatch that makes the same decision; Deploy follows."
resource: ".github/workflows/migrate-database.yml"
tags:
  - runbook
  - github-actions
  - gcp
  - cloud-sql
  - database
  - migration
timestamp: "2026-09-29T13:02:00Z"
status: draft
sources:
  - resource: "infra/control-plane/dev/github_migrations.tf"
  - resource: "services/api/scripts/migrate.py"
  - resource: "services/api/scripts/migrations_report.py"
  - resource: "services/api/migrations/env.py"
covers:
  - ".github/workflows/migrate-database.yml"
  - "infra/control-plane/dev/github_migrations.tf"
  - "infra/main-vm/require-migration-head.sh"
  - "packages/ge-core/tests/test_migration_head_guard.py"
  - "packages/ge-core/tests/test_migration_ci_query.py"
  - "services/api/tests/migration_dml_guard_aliases.py"
  - "services/api/tests/migration_dml_guard_allowlist.py"
  - "services/api/tests/migration_dml_guard_ast.py"
  - "services/api/tests/migration_dml_guard_fresh.py"
  - "services/api/tests/migration_dml_guard_patch.py"
  - "services/api/tests/migration_dml_guard_sa.py"
  - "services/api/tests/migration_dml_guard_sql.py"
  - "services/api/tests/migration_dml_guard_support.py"
  - "services/api/tests/migration_dml_guard_walk.py"
  - "services/api/tests/test_migration_dml_guard.py"
  - "services/api/tests/test_migration_dml_guard_sa.py"
  - "services/api/tests/test_migration_dml_guard_closures.py"
  - "services/api/tests/test_migration_dml_guard_scopes.py"
  - "services/api/tests/test_migration_dml_guard_sinks.py"
verified:
  by: "migrate-in-process-fixes"
  at: "2026-09-30T23:13:43Z"
  method: "Codex on PR 586 (2026-09-30): only the runtime URL (RUNTIME_SOURCE) is read as in-process Cloud SQL; explicit migrator and --url URLs are used as written; sentence edited; two tests red then green. Earlier: Codex on PR 583 (2026-09-30): in_process_instance states the host-less Cloud SQL rule once; the resolver reads it for migrate.py and migrations_report.py, the refusal applies only with an instance, and migrate:status reads in-process; paragraph rewritten; three tests red then green. Earlier: In-process Cloud SQL (2026-09-30): a paragraph says a host-less runtime URL takes its instance from GE_API_CLOUD_SQL_INSTANCE for migrator discovery and that migrate.py refuses instead of dialling it; re-read against migrate.py choose_database_url and main; test_an_in_process_runtime_url_still_finds_the_migrator red then green. Earlier: #532 third round (2026-09-29): Migrate reads the commit from Build's run name (CI's head_sha), since a workflow_run's own head_sha is main's tip; test_migrate_takes_the_commit_from_builds_title red then green. Earlier: #532 second round (2026-09-29): a merge's Migrate decides on and migrates its Build's commit (github.event.workflow_run.head_sha, main on dispatch), not main's tip; read against migrate-database.yml; test_migration_runs_on_owner_dispatch_or_after_build_images red then green. Earlier: #532 review (2026-09-29): Migrate's migrate job and Deploy's apply job queue separately (production-migrate, production-deploy), so a Deploy no longer cancels a newer merge's waiting Migrate; test_a_deploy_never_cancels_a_waiting_migration red then green. Earlier: Deploy every merge (2026-09-29): Migrate follows Build images for every merge; a dispatch makes the same pending decision (no approval with nothing pending); a failed newest run counts as pending, since last-release.sh schema holds releases until a run succeeds; a merge landing during approval makes the run refuse and the next merge asks again; the trust paragraph says workflow_run instead of CI completion. Read against migrate-database.yml, last-release.sh and github_migrations.tf; test_a_hand_deploy_decides_like_a_merge and test_a_failed_newest_run_migrates_even_with_nothing_pending red then green. Earlier: PR 527 third round (2026-09-29): Deploy checks every release against the database head, and a failed newest migration run leaves the head unknown so releases wait for a successful run; a dispatched Migrate while DEPLOY_PAUSED does not deploy; test_deploy_workflow_script and test_release_helpers_script red then green. Earlier: PR 527 review (2026-09-28): Migrate and Deploy share the production-release concurrency group, and Deploy follows only a first attempt; test_deploy_workflow_script red then green. Earlier: Main VM layer 3 (2026-09-28): migrations follow the release window, not CI, decide on the commit they migrate (github.sha), skip while DEPLOY_PAUSED, and Deploy follows; re-read against migrate-database.yml, release-window.yml, deploy.yml and github_migrations.tf; test_deploy_workflow_script red then green. Earlier: 2026-09-20: added that the migration scripts and env.py refuse when no database is named, after the default local URL was removed; re-read against scripts/migrate.py, scripts/migrations_report.py and migrations/env.py; ran migrations_report.py with no URL from an empty directory (refusal, exit 2). Earlier: PR 426 r2 (2026-09-17T16:06:06Z): the pending job finds the last applied migration from the environment's deployment records, so no-op runs cost no API requests; PR 426 (2026-09-17T15:12:20Z): the migrate workflow also runs on CI completion for main when the tested commit added a migration, gated by a pending job; the trust policy accepts workflow_dispatch or workflow_run; dispatch remains for reruns; then as before: Terraform validation and mock plan plus workflow security-contract tests"
  status: pass
stale_after: "2027-01-01T00:00:00Z"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/cloud-sql-database-cutover.md"
depends_on:
  - "okf/architectures/gcp-control-plane.md"
implements: []
supersedes: []
---

# Runbook: Cloud SQL Migrations on Release and on the Hourly Tick

## Release sequence

A merge only builds its images. `Migrate database` starts every hour on a schedule,
from a dispatch, or after `Release` for a published release's tag commit, and `Deploy`
follows it (ADR-0028; a tick's or a release's run is skipped while `DEPLOY_PAUSED` is
`true`, a dispatch runs through it so Deploy stays paused, and nothing retries it after the
pause; `pending` first refuses a commit not on `main` or without a successful Build images
`build` job; a tick instead takes the newest commit since the last release that has one).
The `pending` job starts the migrate
job when `services/api/migrations/versions/` (whose scripts name the schema head) or
`services/zero/publication.json` changed since the last successful `task=database-migration`
deployment in `production`, or when the newest such
deployment did not succeed (or none ever has), since the head is then unknown and only a successful run
clears it (no fallback to legacy `database-migration-dev` records, so the first post-merge run migrates
idempotently to seed the record and `last-release.sh schema-sha` treats the head as unknown until then).
The `migrate` job keeps `environment: database-migration-dev` for GCP OIDC, environment variables, and
its `main`-only branch policy, and opens its explicit `task=database-migration` deployment in `production`
(which has no branch policy, matching `deploy.yml`'s release tasks) pinned to `MIGRATION_SHA` only after
the first guard check passes (so that check's refusal records nothing; a later guard's refusal or any
failure from then on records `failure` and holds releases) and posts its `always()` outcome status; if that final status
POST fails or the runner is lost, the deployment stays `in_progress` and releases wait until a later
Migrate run (the next release's, or a dispatch) succeeds. GitHub Actions also emits a `task=deploy` deployment on `database-migration-dev` stamped
with `GITHUB_SHA` (`main`'s tip), which `pending` and `schema-sha` ignore (`STA-245`). `pending` reads
those `task=database-migration` deployment records, which only real migrate runs create, and
diffs that range with `git` (no file cap) up to the commit it migrates: the release's
commit, read from `Release`'s run name, never `main`'s tip, which may have moved on. A
deployment whose newest status is `inactive` counts as successful, since
GitHub writes that status only over a `success` ([main VM runbook](main-vm.md)).
Otherwise it starts nothing. `Deploy` follows it, so production's code and schema change
with the same release ([main VM runbook](main-vm.md)). The repository owner can also
dispatch it from `main` to deploy by hand; a dispatch makes the same decision, so it
migrates only when a migration is pending. Beast's release healer
(`scripts/release_healer.py`), when explicitly started, can re-run a missing or failed Build
for `main`'s tip (or the CI it follows) so a release can name it; it never dispatches Migrate
([main VM runbook](main-vm.md)). A release of a commit behind a migration on `main` is
refused before its production Deployment opens, so the refusal records no failed run and
holds no later release. Either way the workflow and GCP
trust policy bind the run to immutable actor ID `130847618` (for a release, the actor
who published it; for a tick, the account that last changed its cron line) and to the
`workflow_dispatch`, `workflow_run` or `schedule` event; a release's
Migrate runs by `workflow_run` on `main`, because a run on the `release` event would carry
the tag's ref, which that trust policy and the environment's branch policy refuse. The job refuses
any other actor, ref, or rerun. `infra/main-vm/require-migration-head.sh` rechecks that the commit is `main`, or one
`main` has moved past whose migrations versions tree and Zero publication
list (`services/zero/publication.json`) still match `main`'s (GitHub queued runs 15-30 minutes on 2026-10-19 while later merges landed), and
selects the newest completed push-triggered CI run for the exact SHA and `main` branch
from returned metadata, requiring success without the optional API status filter,
before loading the private
dependency credential or installing dependencies, again immediately before authenticating
to GCP, and once more before upgrading. The final guard confines the GitHub token to its
own step before the database upgrade and report. The guard runs from a sparse checkout of the
workflow's own commit that holds the script and `scripts/retry_network.sh`, so each of its
GitHub reads (like the `pending` job's deployment scan and the `migrate` job's deployment status POSTs) runs again after a network blip, at
2, 4 and 8 seconds ([main VM runbook](main-vm.md)), instead of refusing the migration.
A newer migration on `main` refuses the run and
is applied by a release that carries it. A release's Deploy waits on
its migrate run. The `database-migration-dev` environment has a `main` branch policy and no
required reviewer (GitHub API, 2026-12-24; on 2026-12-16 it named davidbzyk), and none of the 12
Migrate runs created from 22:02 UTC on 23 December to 09:50 UTC on 24 December has an approval on
record. The migrate job starts by itself whenever `pending` sets `migrate=true`: a migration
changed since the last applied run, no applied run on record, or a newest migration run that did
not succeed. A release with `migrate=false` does not reach the job. The owner actor and workflow
restrictions are the authorization boundary.

Deploy reports an unfinished migration's state. An unpaused automatic Deploy
skips its apply when the unfinished migration's commit is a strict descendant
of its release commit on fetched `main`. The Migrate completion event starts the newer Deploy
after success, with its own schema check. Failed or unknown schema records
still hold deployment, including manual rollbacks.

With hosted selection enabled, the pending job saves its selected Build
attempt and digest payload or an explicit public-only choice in the
`hosted-release` artifact. A skipped job leaves an earlier successful
build of that SHA eligible. If only skipped jobs qualify, Migrate uses
the last successful production release's pair when present. It compares
migration files at the pair's two commits and keeps the requested commit
for infrastructure. Deploy reads this run's choice even if the
schema needs no upgrade. Only a migration that runs opens a database
Deployment. A later code-only release checks its expected heads against
the latest migration record.

The first hosted revision requires migration. If the other checks found
nothing pending and the hosted SHA changed, `pending` compares the last
applied hosted commit with the selected one using
`require-migration-head.sh --hosted-changed`. Changes under `migrations/versions/`
or `hosted_web/**/zero/**`, or to `ge_hosted/features.toml`, trigger migration.
A rename counts if either name matches. The job also requests migration if
the comparison returns at least 300 files or a status other than `ahead` or
`identical`.

For a pair, the `migrate` job mints a read-only GitHub App token, checks out
`.hosted` with `persist-credentials: false` and verifies both checkout roots
and revisions with `scripts/hosted_checkout.py verify`. The public guard
still checks CI and the schema files against public `main`. The hosted guard
accepts hosted `main` or an ancestor. Build already checked the hosted
revision, so a newer migration on hosted `main` can wait for its own release.

For a pair, after the first guard passes and before the production Deployment
opens, the job sets up `.nvmrc`'s Node release, stages combined Zero sources
with `.hosted/scripts/assemble_web_zero.py` (`--profile production`), removes
the staged core copy of `publication.json`, installs Zero's locked non-dev
dependencies without lifecycle scripts
(`npm ci --omit=dev --ignore-scripts --no-audit --no-fund`), runs
`npm run publication`, and copies the generated file to
`services/zero/publication.json`. Because this runs before `Open the
Deployment`, Harbor auth, Cloud SQL Auth Proxy setup, GCP authentication, and
database access, an assembly, install, or generation failure stops Migrate
without touching the database and records no failed migration Deployment that
would hold later releases or rollbacks.

Once open, the `task=database-migration` Deployment records `public_commit`,
`private_commit`, `release_id` and the control-plane image's comma-joined
effective heads (`alembic_head`). The job stages both chains with
`.hosted/scripts/assemble_migrations.py` and removes `.hosted` under `always()`.
If the selected scripts lack a hosted revision already in the database,
Alembic stops at `Can't locate revision` before applying migrations. The
Deployment is open by then, so the failure holds releases until a later
migration succeeds. Without a pair the workflow skips Node setup and both
assembly steps, using public's committed scripts and `services/zero/publication.json`.

The job installs the locked API environment before assembly. It exchanges
GitHub's OIDC token for the dedicated Cloud SQL migrator identity, starts
the pinned Cloud SQL Auth Proxy, runs `scripts/migrate.py`
(`alembic upgrade heads`, with `env.py`'s `_targets_head()` matching
`context.get_head_revisions()`), and requires `migrations_report.py` to report
the effective head(s) (`head <rev>` or `heads <r1>,<r2>`) with zero pending
migrations. After Alembic, `scripts/migrate.py` also converges Zero's publication to `services/zero/publication.json` (`ge_api.db.zero_publication`); that step is skipped when the publication does not exist, and any failure prints a `::warning` annotation and never fails the job, so the next migrate run retries. The `migrate` job waits in Deploy's `production-deploy` queue
([ADR-0028](../adrs/adr-0028-deploys-ship-on-a-release.md), decision 11), so it starts only
once a running `apply` has finished. An in-progress migration is never cancelled, and
neither is a waiting one. Deploy checks the effective heads before rollout and treats them
as unknown after a failed migration. Only a migration applied outside that queue, such as
one run by hand, can land after that check. A worker starting with mismatched heads can
refuse to poll while the VM reports `healthy`. Check the worker logs and ship a release matching the database.
After hosted migrations apply, recovery requires a combined release.
A rerun of a failed migration run skips its guarded jobs, so it never starts
Deploy. Dispatch Migrate once the matching Build succeeds.

Alembic also holds a PostgreSQL session advisory lock, so
operator and workflow invocations cannot migrate the database concurrently.
After taking that lock, Alembic snapshots what Zero 1.12 compares before keeping its copy
(each published column's name, attnum, type and NOT NULL, and each table's primary key and
oid) and compares it before each real transaction commit (STA-583). A changed fingerprint advances
`zero_publication_revisions` and queues `pg_notify('ge_zero_publication_changed', 'ge_zero_display')` with the DDL, including
the commit before an autocommit block; its callback runs before
`guard_replay_after_partial_commit` marks COMMIT started. Converge and first-time bootstrap also notify with their
publication DDL, except when converge only adds tables or columns that the running Zero applies
in place ([ADR-0123](../adrs/adr-0123-add-to-live-sync-in-place.md)); its log line then says
`changed in place: <tables>`. A later migrate run leaves Zero its copy permissions on a table it has
not finished copying, and adds `copy permissions kept on <tables>` to that line (2026-12-31, STA-1347).
If Zero's log still shows `permission denied` for a copy, a migrate run that changes nothing about
that table does not lend them again. The statements below then make Zero copy everything afresh. Publication-affecting DDL must use a transaction under this hook;
out-of-band DDL must increment the matching `zero_publication_revisions.generation`
and notify in the same transaction. The Zero login can read the table's name and generation columns;
if the marker or grant is missing, the launcher fails rather than reusing the replica. This
installs no privileged global DDL trigger.

For out-of-band DDL affecting `ge_zero_display`, run these statements in its DDL transaction:

```sql
INSERT INTO public.zero_publication_revisions (name, generation)
VALUES ('ge_zero_display', 1)
ON CONFLICT (name) DO UPDATE
SET generation = zero_publication_revisions.generation + 1;
SELECT pg_notify('ge_zero_publication_changed', 'ge_zero_display');
```

Once it holds the advisory lock, every migration transaction gets `lock_timeout = '2s'`
(`MIGRATION_LOCK_TIMEOUT_SECONDS`), including the one Alembic reopens after an
`autocommit_block`. A revision blocked by live traffic gives up its tables instead of holding
them while it waits, and a read queued behind its pending lock waits at most 2 s:

- 2026-10-27: a migration held `tasks` exclusively behind a leaked session and stalled every read.
- 2026-11-15, 09:07 to 09:26 UTC: 30 s waits behind a 30-minute local `score-projection-check`
  read queued `job_submissions` reads for 19 minutes.

Statements inside an `autocommit_block` (enum values, `VALIDATE CONSTRAINT`, `CREATE INDEX
CONCURRENTLY`) keep no limit, because they block no reads or writes while they wait. The advisory
lock is taken first, so migrators still queue for each other.

An upgrade loses its attempt when Postgres cancels it to break a deadlock with live traffic
(SQLSTATE 40P01) or when one of its lock waits passes that limit (SQLSTATE 55P03). It then
starts again on a fresh connection (`ge_api.db.migration_retry`, called from `migrations/env.py`):

- The pauses before attempts 2, 3 and onward are 5, 10, 20 and 40 s, then 60 s every time, so while a
  long holder keeps its lock, reads queue for 2 s about once a minute.
- There is no attempt limit; the job sets no timeout (2026-11-24), so a run that never applies ends at GitHub's 360-minute default.
- Each lost attempt prints the oldest other transaction holding a lock on a non-catalog table
  (pid, user, application, client address, state, age and those tables) as the likely winner.
  A cancelled wait no longer shows its blocker, and `ge-dev-migrator` reads other sessions
  through `pg_read_all_stats`. Query text is left out of the line, because it can carry
  literal values into migrate logs. If the lookup itself fails, the line says
  "lock holder unknown" and the retry goes ahead.

The release runner targets `heads` (matching `context.get_head_revisions()`), so each
completed revision commits with its Alembic stamp. A retry reads the stored heads and
resumes with the first unapplied revision.
Older and relative targets keep one outer transaction, so a refused downgrade rolls
back its earlier steps. Standalone version-table setup commits in its outer transaction.
If an autocommit block already committed part of the failed revision,
`guard_replay_after_partial_commit` fails a lock loss with `LockLossAfterCommit`. For
older and relative targets, it covers the whole attempt. Any other error still fails the run.

A migration that changes many trials in one statement queues one `score_refresh_queue` row
per job, and the flush that follows fires the stored page flag trigger once per queued row.
The planner reads the queue's size from statistics taken while it was empty. Since revision
`9c4e7a2d5f18` the flag functions probe the queue per task and no longer depend on those
statistics, so no migration has to prepare for them. The shared re-key
(`migrations/round_identity_rekey.py`) still runs `ANALYZE score_refresh_queue` after its
bulk update and before `SET CONSTRAINTS ALL IMMEDIATE`, because `e7b2c9d4a1f6` runs before
that revision. Before either, on 2026-11-12, revision `e7b2c9d4a1f6` sat in
that flush until the job's then 60-minute timeout while app sessions queued behind its row locks
on the stored page tables. A migrate job GitHub ends at that timeout does not end its
database session: Postgres finishes the statement it is in, so the session keeps its locks,
its work can never commit, and the next migrate run waits behind it on the advisory lock.
End it as [the main VM runbook](main-vm.md) says for a stall (`pg_terminate_backend` on the
root holder, guarded on its `backend_start`), from a session of the migrator role, then
cancel the queued run and dispatch `migrate-database.yml` once the cause is fixed.

Neither script has a database to fall back to. `ApiSettings.database_url` defaults to
empty and `required_database_url` refuses it (2026-09-20: the old one named a local `ge` that development left for Cloud
SQL, and a process with no `.env` migrated that stale copy as recently as
2026-09-18). `migrate.starting_database_url` requires `GE_API_DATABASE_URL` unless
the migrator's own URL is set; with neither, `migrate.py` and
`migrations_report.py` print the refusal and exit 2, and Alembic's `env.py` raises
`DatabaseNotConfigured` instead of receiving an empty target
(`test_nothing_is_migrated_when_no_database_was_named`).

An in-process runtime URL (no host, `GE_API_CLOUD_SQL_INSTANCE` set) names its
instance through that setting: `in_process_instance` reads it for every caller, so
`choose_database_url` finds the migrator for `migrate.py` and `migrations_report.py`
alike. With no migrator found, `migrate.py` refuses rather than dialling the host-less
URL, since the runtime identity has no DDL, and `migrate:status` reads the revision
in-process through `ge_api.db.cloud_sql.connect_one`. Only the runtime URL is read that way: an explicit
`GE_MIGRATE_DATABASE_URL` or `migrate:status --url` is used as written, and a host-less URL
with no instance set is a local Unix-socket URL, migrated as written
(`test_a_host_less_url_without_an_instance_is_migrated_as_written`).

The trust policy binds the immutable actor, repository, and owner IDs and the
repository's immutable OIDC subject prefix. It also requires the dispatch,
`workflow_run` or `schedule` event, the direct workflow's `workflow_ref` from `main`, and the
exact environment, so a repository rename or recycled name does not transfer
migration authority.

## One-time setup

1. Review and apply the control-plane Terraform. Record these outputs:

   ```sh
   mise exec -- terraform -chdir=infra/control-plane/dev output -raw migration_workload_identity_provider
   mise exec -- terraform -chdir=infra/control-plane/dev output -raw migrator_service_account
   mise exec -- terraform -chdir=infra/control-plane/dev output -raw instance_connection_name
   mise exec -- terraform -chdir=infra/control-plane/dev output -raw database_name
   ```

2. Confirm the repository OIDC settings report the immutable subject prefix
   recorded in `github_oidc_subject_prefix`. The GCP condition intentionally
   matches this repository setting rather than GitHub's mutable default subject.

   ```sh
   gh api repos/davidbzyk/general-environments/actions/oidc/customization/sub \
     --jq '{use_immutable_subject,sub_claim_prefix}'
   ```

3. Create the GitHub Environment `database-migration-dev` and restrict its
   deployment branch to `main`. Its variables are available only to this job.
4. Add these environment variables using the Terraform outputs:

   | GitHub variable | Terraform output |
   | --- | --- |
   | `GCP_WORKLOAD_IDENTITY_PROVIDER` | `migration_workload_identity_provider` |
   | `GCP_MIGRATOR_SERVICE_ACCOUNT` | `migrator_service_account` |
   | `GCP_CLOUD_SQL_INSTANCE` | `instance_connection_name` |
   | `GE_DATABASE_NAME` | `database_name` |

5. Set `GE_MIGRATION_APPROVAL_GATE=configured` only after the environment and
   all four variables are saved. The workflow refuses to connect without that
   marker.
6. Keep the existing repository secret `HARBOR_PATCHES_DEPLOY_KEY` available to
   the environment. It remains read-only and is used only to install the locked
   API dependency graph.

## Running and verifying

When a release carries a migration, the run appears under **Actions → Migrate
database** after its **Release** run and, when `pending` sets `migrate=true`, runs its `migrate` job; `Deploy` releases once
it succeeds. To run it by hand, open **Run workflow**, select `main`, inspect that
commit's migrations, and dispatch it. The job summary records the ordered migration
chain and must end with the repository head and `0 pending`; that last line is the whole
check (2026-11-07), so a queued run that checked out code older than its workflow verifies
the same way.

If a newer migration landed on `main` before the job runs, the job fails
before GCP authentication and releases wait, since the newest migration run failed; a
later merge with no migration does not stop it (`require-migration-head.sh`). Cut a release
of a commit that carries the newer migration, or dispatch a new run once CI passes on
`main`'s tip.
Do not rerun the stale job.
If Alembic fails, leave application deployment stopped, inspect the migration
and proxy diagnostics, and use the migration's tested recovery procedure before
retrying.

### Campaign viewer repair (STA-1024-B)

After the pass-4 viewer projection has shipped, run `uv run ge-ingest
campaign-viewer-repair --dry-run` to list each campaign UUID and candidate-pair count.
Dry run uses read-only transactions; it does not write. For a repair, obtain the
principal's approval for the production write, then run `uv run ge-ingest
campaign-viewer-repair`. Each campaign commits separately and prints its UUID and
queued-pair count after commit. Restart with `--after <last-committed-campaign-uuid>`;
if the last cursor was lost, repeating a campaign is safe. With no `--after`, the
command starts at the beginning. The candidates include stored rows and the three
participant sources, including orphan stored campaign IDs. The existing pass-4
settlement computes the viewer values and removes extra rows under its pair locks.

Run `uv run ge-ingest campaign-viewer-repair --audit` to compare complete expected
and stored viewer rows in both directions in one read-only repeatable-read transaction.
The two counts are missing-or-different and extra-or-different; a row with wrong
fields contributes to both counts. Exit status is zero only when both counts are
zero. The web reader switchover waits for the production repair and a zero audit.

Keep migrations bounded to schema and small data changes. Run large backfills
as resumable application jobs before or after the schema migration rather than
holding the migration runner indefinitely (on `2026-12-04`, revision `e3b7a9d41c20`
ran in Migrate `47280581305` from `06:21` to `08:00` UTC).
`services/api/tests/test_migration_dml_guard.py` (alongside the focused bypass suites
`services/api/tests/test_migration_dml_guard_sa.py`,
`services/api/tests/test_migration_dml_guard_scopes.py`, and
`services/api/tests/test_migration_dml_guard_sinks.py`, all backed by
`services/api/tests/migration_dml_guard_support.py`,
`services/api/tests/migration_dml_guard_aliases.py`,
`services/api/tests/migration_dml_guard_ast.py`,
`services/api/tests/migration_dml_guard_fresh.py`,
`services/api/tests/migration_dml_guard_patch.py`,
`services/api/tests/migration_dml_guard_sa.py`,
`services/api/tests/migration_dml_guard_sql.py`,
`services/api/tests/migration_dml_guard_walk.py`, and
`services/api/tests/migration_dml_guard_allowlist.py`, with
`test_migrations_require_bounded_dml` and `test_migration_dml_allowlist_is_dated`)
enforces this statically on every file
under `services/api/migrations/versions/`: outside the dated allowlist
(`_DATED_MIGRATION_DML_ALLOWLIST`), `while` loops are banned and any top-level DML or
executing statement (`INSERT`, `UPDATE`, `DELETE`, `MERGE`, `TRUNCATE`, `COPY`, `DO`,
`CALL`, `CLUSTER`, `VACUUM FULL` / `VACUUM (FULL ...)`, `REFRESH MATERIALIZED`,
`CREATE [MATERIALIZED VIEW | [GLOBAL|LOCAL] [TEMP] TABLE] ... AS\s*\(* SELECT/WITH/VALUES/TABLE`,
`SELECT ... INTO`, `SELECT <fn>(...)` including behind `WITH` CTEs, `VALUES <fn>(...)`, `ALTER TABLE ... USING`,
`EXPLAIN ... ANALYZE`, `PREPARE`, `EXECUTE`, `op.bulk_insert`, `executemany`, `copy_expert`,
`copy_from`, `copy_to`, `executescript`, `bulk_insert_mappings`, or `bulk_update_mappings`)
or unresolvable dynamic SQL in `.execute(...)`, `.exec_driver_sql(...)`, `.scalar(stmt)`,
`.scalars(stmt)`, aliases thereof (including dotted attributes, subscript container values, and `.__call__`/`__getattribute__`), or sink references passed as call arguments outside trigger/function/view DDL (only SQLAlchemy `sa.text` / imported `text` helpers resolve statically) requires an unambiguous inline or immediately
preceding `# bounded: <why>` Python comment. Pure constant `SELECT` statements without `INTO`
or function calls and schema DDL such as `CREATE INDEX`, `ALTER TABLE ... TYPE` without `USING`,
`ADD COLUMN ... DEFAULT`, or `GENERATED ... STORED` inside `.execute(...)` are not flagged statically.
The static walk keeps closure definitions local in mutually exclusive `if`, `match`,
and ordinary exception-handler/else branches, then retains all possible definitions at
the join; a try body can reach its handlers, and except-star handlers can coexecute. The scanner
checks shadowing for every trusted container builtin; structural pattern captures are local bindings.
An `sa.text` clause is mutable, so its SQL resolves only inline at a checked call or through a
name whose every load in the file is the statement argument (first positional or
`statement=`) of a checked call on `op`, `op.get_bind()` or a name bound only to
`op.get_bind()` (each used only as `name.attr`); a list,
tuple or dict holding a clause never resolves, so executing its elements needs the marker.
A dict literal's SQL is its keys, and its values never resolve. Since 2026-12-08
(`STA-600`), a comprehension that only reads the dict's `.keys()`, `.values()` or `.items()`
leaves those keys resolved, as a `for` loop already did. Mutating the dict, or passing it
to a call that could change it, still drops them.
A namespace dictionary (`globals()`, `vars(...)`, `sys.modules`, a module's `__dict__`) passed
to a call counts as exposed in every form except `.keys()`, including `.get(...)`.
The test enforces only marker presence rather than verifying the stated bound; pre-existing
allowlisted revisions from on or before `2026-12-04` are pinned by total
violation count per file rather than per-statement or standalone `while`-loop checks, while
revisions outside the allowlist are checked per statement and for `while` loops.
Since 2026-12-08 (`STA-645`) both tests run one case per migration file, so a failure
names the file it found.
The pre-cutoff plugin-history revision in PR #3403 has two full-table backfills;
its source locks lasted at most 270 ms in a PostgreSQL 18 replay with 10,000 rows per source.
