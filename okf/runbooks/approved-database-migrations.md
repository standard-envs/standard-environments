---
type: runbook
title: "Runbook: Approved Cloud SQL Migrations"
description: "Migrate the GE database after every merge that added a migration, or on an owner dispatch that makes the same decision; Deploy follows."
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
verified:
  by: "migrate-in-process-fixes"
  at: "2026-09-30T23:13:43Z"
  method: "Codex on PR 586 (2026-09-30): only the runtime URL (RUNTIME_SOURCE) is read as in-process Cloud SQL; explicit migrator and --url URLs are used as written; sentence edited; two tests red then green. Earlier: Codex on PR 583 (2026-09-30): in_process_instance states the host-less Cloud SQL rule once; the resolver reads it for migrate.py and migrations_report.py, the refusal applies only with an instance, and migrate:status reads in-process; paragraph rewritten; three tests red then green. Earlier: In-process Cloud SQL (2026-09-30): a paragraph says a host-less runtime URL takes its instance from GE_API_CLOUD_SQL_INSTANCE for migrator discovery and that migrate.py refuses instead of dialling it; re-read against migrate.py choose_database_url and main; test_an_in_process_runtime_url_still_finds_the_migrator red then green. Earlier: #532 third round (2026-09-29): Migrate reads the commit from Build's run name (CI's head_sha), since a workflow_run's own head_sha is main's tip; test_migrate_takes_the_commit_from_builds_title red then green. Earlier: #532 second round (2026-09-29): a merge's Migrate decides on and migrates its Build's commit (github.event.workflow_run.head_sha, main on dispatch), not main's tip; read against migrate-database.yml; test_migration_runs_on_owner_dispatch_or_after_build_images red then green. Earlier: #532 review (2026-09-29): Migrate's migrate job and Deploy's apply job queue separately (production-migrate, production-deploy), so a Deploy no longer cancels a newer merge's waiting Migrate; test_a_deploy_never_cancels_a_waiting_migration red then green. Earlier: Deploy every merge (2026-09-29): Migrate follows Build images for every merge; a dispatch makes the same pending decision (no approval with nothing pending); a failed newest run counts as pending, since last-release.sh schema holds releases until a run succeeds; a merge landing during approval makes the run refuse and the next merge asks again; the trust paragraph says workflow_run instead of CI completion. Read against migrate-database.yml, last-release.sh and github_migrations.tf; test_a_hand_deploy_decides_like_a_merge and test_a_failed_newest_run_migrates_even_with_nothing_pending red then green. Earlier: PR 527 third round (2026-09-29): Deploy checks every release against the database head, and a failed newest migration run leaves the head unknown so releases wait for a successful run; a dispatched Migrate while DEPLOY_PAUSED does not deploy; test_deploy_workflow_script and test_release_helpers_script red then green. Earlier: PR 527 review (2026-09-28): Migrate and Deploy share the production-release concurrency group, and Deploy follows only a first attempt; test_deploy_workflow_script red then green. Earlier: Main VM layer 3 (2026-09-28): migrations follow the release window, not CI, decide on the commit they migrate (github.sha), skip while DEPLOY_PAUSED, and Deploy follows; re-read against migrate-database.yml, release-window.yml, deploy.yml and github_migrations.tf; test_deploy_workflow_script red then green. Earlier: 2026-09-20: added that the migration scripts and env.py refuse when no database is named, after the default local URL was removed; re-read against scripts/migrate.py, scripts/migrations_report.py and migrations/env.py; ran migrations_report.py with no URL from an empty directory (refusal, exit 2). Earlier: PR 426 r2 (2026-09-17T16:06:06Z): the pending job finds the last applied migration from the environment's deployment records, so no-op runs cost no API requests; PR 426 (2026-09-17T15:12:20Z): the migrate workflow also runs on CI completion for main when the tested commit added a migration, gated by a pending job; the trust policy accepts workflow_dispatch or workflow_run; dispatch remains for reruns; then as before: Terraform validation and mock plan plus workflow security-contract tests"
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

Every merge runs `Migrate database` once its `Build images` run succeeds (a merge's
run is skipped while `DEPLOY_PAUSED` is `true`). Its `pending` job starts the migrate
job when `services/api/migrations/versions/` or the schema revision changed since the
last successful deployment to the migration environment, or when the newest such
deployment did not succeed, since the head is then unknown and only a successful run
clears it. It reads those deployment records, which only real migrate runs create, and
diffs that range with `git` (no file cap) up to the commit it migrates: the commit CI
tested, read from `Build images`' run name, never `main`'s tip, which another actor may
have moved.
Otherwise it starts nothing. `Deploy` follows it, so production's code and schema change
with the same merge ([main VM runbook](main-vm.md)). The repository owner can also
dispatch it from `main` to deploy by hand; a dispatch makes the same decision, so it
asks for approval only when a migration is pending. Either way the workflow and GCP
trust policy bind the run to immutable actor ID `130847618` (for a merge, the actor
who pushed it) and to the `workflow_dispatch` or `workflow_run` event. The job refuses
any other actor, ref, or rerun. It rechecks that the commit is still current `main`,
and requires a successful push-triggered CI run for the exact SHA before loading the
private dependency credential or installing dependencies, then repeats the gate
immediately before authenticating to GCP. The protected environment's approval prompt
therefore appears exactly when a merge carries a migration, and that merge's release
waits on it.

After approval, GitHub exchanges its OIDC token for the dedicated Cloud SQL
migrator identity. The job starts the pinned Cloud SQL Auth Proxy, installs the
locked API environment, runs `scripts/migrate.py`, and requires
`migrations_report.py` to report the repository head with zero pending
migrations. The `migrate` job queues alone (`production-migrate`) and an in-progress
migration is never cancelled; a newer migration replacing a waiting one covers it. It no
longer shares Deploy's queue, where a Deploy joining could cancel the newer merge's waiting
Migrate (#532). Deploy refuses a release whose Alembic head is not the database's, and
treats the head as unknown after a failed migration run, so older code never releases
onto a newer schema; a migration landing mid-rollout fails that release's health check
and the newer release behind it ships. A rerun of a failed migration run skips its
guarded jobs, so it never starts Deploy; dispatch Migrate instead. Alembic also holds a PostgreSQL session advisory lock, so
operator and workflow invocations cannot migrate the database concurrently.

Neither script has a database to fall back to. `ApiSettings.database_url` has no
default (2026-09-20: the old one named a local `ge` that development left for Cloud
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
repository's immutable OIDC subject prefix. It also requires the dispatch or
`workflow_run` event, the direct workflow's `workflow_ref` from `main`, and the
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

## Tracing a merge's release

Start from the merge commit (`gh pr view <n> --json mergeCommit,mergedAt`) and list each
workflow's runs (`gh run list --workflow <file> --limit 20 --json
databaseId,displayTitle,headSha,status,conclusion,url`). `Build images` and `Migrate
database` name the commit in their run titles. A Deploy run's `headSha` can be a newer
`main` tip, so read the commit it released from its log (`gh run view <id> --log`, the
`"commit":"<sha>"` fields). A badge is not evidence: Migrate is proven by the log's
repository head and `0 pending`, or by the pending job deciding nothing changed, and
Deploy by the released commit plus the page or API it changed. Report build, migrate,
deploy and browser checks separately, and keep following a run that is still going.

When a run fails, read the failing job and step (`gh run view <id> --log-failed`) and check
whether a newer merge's release already superseded it. Read the workflow's conditions
(current-`main` check, first-attempt only, `DEPLOY_PAUSED`, concurrency) before acting: a
rerun of a failed migration run skips its guarded jobs and never starts Deploy, so dispatch
Migrate from `main` instead, and a failed Alembic upgrade follows "Approval and
verification" below.

Localhost reads the shared Cloud SQL database unless it runs the isolated stack
([isolated worktree dev stack](isolated-worktree-dev-stack.md)), and a fast-forwarded
local `main` can reload before its merge's migration finishes. A missing column on
localhost is then that gap, so follow the merge's run and retry once the schema
verifies. A local `mise run migrate:status` failing with
`iam.serviceAccounts.getAccessToken` says only that this machine cannot impersonate the
migrator; Actions migrates with its own workload identity.

## Approval and verification

When a merge carries a migration, the run appears under **Actions → Migrate
database** by itself and waits on the environment approval; `Deploy` releases once
it succeeds. To run it by hand, open **Run workflow**, select `main`, inspect that
commit's migrations, and dispatch it. The job summary records the ordered migration
chain and must end with the repository head and `0 pending`.

If `main` moved before the approved job runs (another merge landed while it waited),
the job fails before GCP authentication and releases wait, since the newest
migration run failed. The next merge's run migrates again and asks for approval
again; with no merge coming, wait for CI on the newer commit and dispatch a new run.
Do not rerun the stale job.
If Alembic fails, leave application deployment stopped, inspect the migration
and proxy diagnostics, and use the migration's tested recovery procedure before
retrying.

Keep migrations bounded to schema and small data changes. Run large backfills
as resumable application jobs before or after the schema migration rather than
holding the migration runner indefinitely.
