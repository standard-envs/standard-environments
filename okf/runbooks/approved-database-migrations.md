---
type: runbook
title: "Runbook: Approved Cloud SQL Migrations"
description: "Migrate the GE database in the release window (nightly or started by the owner) when main added a migration, or on an explicit owner dispatch; Deploy follows."
resource: ".github/workflows/migrate-database.yml"
tags:
  - runbook
  - github-actions
  - gcp
  - cloud-sql
  - database
  - migration
timestamp: "2026-09-29T00:50:00Z"
status: draft
sources:
  - resource: "infra/control-plane/dev/github_migrations.tf"
  - resource: "services/api/scripts/migrate.py"
  - resource: "services/api/scripts/migrations_report.py"
  - resource: "services/api/migrations/env.py"
covers:
  - ".github/workflows/migrate-database.yml"
  - "infra/control-plane/dev/github_migrations.tf"
verified:
  by: "claude/main-vm-3-release"
  at: "2026-09-29T00:50:00Z"
  method: "PR 527 third round (2026-09-29): Deploy checks every release against the database head, and a failed newest migration run leaves the head unknown so releases wait for a successful run; a dispatched Migrate while DEPLOY_PAUSED does not deploy; test_deploy_workflow_script and test_release_helpers_script red then green. Earlier: PR 527 review (2026-09-28): Migrate and Deploy share the production-release concurrency group, and Deploy follows only a first attempt; test_deploy_workflow_script red then green. Earlier: Main VM layer 3 (2026-09-28): migrations follow the release window, not CI, decide on the commit they migrate (github.sha), skip while DEPLOY_PAUSED, and Deploy follows; re-read against migrate-database.yml, release-window.yml, deploy.yml and github_migrations.tf; test_deploy_workflow_script red then green. Earlier: 2026-09-20: added that the migration scripts and env.py refuse when no database is named, after the default local URL was removed; re-read against scripts/migrate.py, scripts/migrations_report.py and migrations/env.py; ran migrations_report.py with no URL from an empty directory (refusal, exit 2). Earlier: PR 426 r2 (2026-09-17T16:06:06Z): the pending job finds the last applied migration from the environment's deployment records, so no-op runs cost no API requests; PR 426 (2026-09-17T15:12:20Z): the migrate workflow also runs on CI completion for main when the tested commit added a migration, gated by a pending job; the trust policy accepts workflow_dispatch or workflow_run; dispatch remains for reruns; then as before: Terraform validation and mock plan plus workflow security-contract tests"
  status: pass
stale_after: "2026-10-10T00:00:00Z"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/cloud-sql-database-cutover.md"
depends_on:
  - "okf/architectures/gcp-control-plane.md"
implements: []
supersedes: []
---

# Runbook: Approved Cloud SQL Migrations

## Release sequence

A merge does not migrate. After the `Release window` run (nightly at 07:00 UTC, or
`gh workflow run release-window.yml`; skipped while `DEPLOY_PAUSED` is `true`), the
`Migrate database` workflow runs when `services/api/migrations/versions/` or the
schema revision changed since the last successful deployment to the migration
environment (a `pending` job reads those deployment records, which only real
migrate runs create, and diffs that range up to the commit it migrates with `git`,
which has no file cap, starting nothing otherwise). `Deploy` follows it, so
production's code and schema change in the same window ([main VM runbook](main-vm.md)).
The repository owner can also dispatch it from `main` for a rerun. Either way the
workflow and GCP trust policy bind the run to immutable actor ID `130847618` (for
the window, the schedule's actor: whoever last changed its cron) and to the
`workflow_dispatch` or `workflow_run` event. The job refuses any other
actor, ref, or rerun. It rechecks that the commit is still current `main`, and
requires a successful push-triggered CI run for the exact SHA before loading
the private dependency credential or installing dependencies, then repeats the
gate immediately before authenticating to GCP. The protected environment's
approval prompt therefore appears exactly when a window carries a migration, and
that night's release waits on it.

After approval, GitHub exchanges its OIDC token for the dedicated Cloud SQL
migrator identity. The job starts the pinned Cloud SQL Auth Proxy, installs the
locked API environment, runs `scripts/migrate.py`, and requires
`migrations_report.py` to report the repository head with zero pending
migrations. Migrations and Deploy share one concurrency group
(`production-release`), so no window migrates while a release is rolling out, and an
in-progress migration is never cancelled. Deploy also refuses a release whose Alembic
head is not the database's, and treats the head as unknown after a failed migration run,
so a later window's migration that wins the queue never meets older code. A rerun of a failed migration run skips its
guarded jobs, so it never starts Deploy; open a new window instead. Alembic also holds a PostgreSQL session advisory lock, so
operator and workflow invocations cannot migrate the database concurrently.

Neither script has a database to fall back to. `ApiSettings.database_url` has no
default (2026-09-20: the old one named a local `ge` that development left for Cloud
SQL, and a process with no `.env` migrated that stale copy as recently as
2026-09-18). `migrate.starting_database_url` requires `GE_API_DATABASE_URL` unless
the migrator's own URL is set; with neither, `migrate.py` and
`migrations_report.py` print the refusal and exit 2, and Alembic's `env.py` raises
`DatabaseNotConfigured` instead of receiving an empty target
(`test_nothing_is_migrated_when_no_database_was_named`).

The trust policy binds the immutable actor, repository, and owner IDs and the
repository's immutable OIDC subject prefix. It also requires the dispatch or
CI-completion event, the direct workflow's `workflow_ref` from `main`, and the
exact environment, so a repository rename or recycled name does not transfer
migration authority.

## One-time setup

1. Review and apply the control-plane Terraform. Record these outputs:

   ```sh
   terraform -chdir=infra/control-plane/dev output -raw migration_workload_identity_provider
   terraform -chdir=infra/control-plane/dev output -raw migrator_service_account
   terraform -chdir=infra/control-plane/dev output -raw instance_connection_name
   terraform -chdir=infra/control-plane/dev output -raw database_name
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

## Approval and verification

When a release window finds a migration, the run appears under **Actions →
Migrate database** by itself and waits on the environment approval; `Deploy`
releases once it succeeds. Otherwise open **Run workflow**, select `main`, inspect
that commit's migrations, and dispatch it. The job summary
records the ordered migration chain and must end with the repository head and
`0 pending`.

If `main` moved before dispatch execution, the job fails before GCP
authentication. Wait for CI on the newer commit and dispatch a new run. Do not
rerun the stale job.
If Alembic fails, leave application deployment stopped, inspect the migration
and proxy diagnostics, and use the migration's tested recovery procedure before
retrying.

Keep migrations bounded to schema and small data changes. Run large backfills
as resumable application jobs before or after the schema migration rather than
holding the migration runner indefinitely.
