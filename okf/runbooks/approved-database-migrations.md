---
type: runbook
title: "Runbook: Approved Cloud SQL Migrations"
description: "Migrate the GE development database after green main CI and an explicit owner dispatch."
resource: ".github/workflows/migrate-database.yml"
tags:
  - runbook
  - github-actions
  - gcp
  - cloud-sql
  - database
  - migration
timestamp: "2026-09-10T23:44:40Z"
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
  by: "terraform/1.16.0 and pytest"
  at: "2026-09-10T23:44:40Z"
  method: "Terraform validation and mock plan plus workflow security-contract tests"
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

After `CI` succeeds on `main`, the repository owner approves the migration by
manually dispatching the `Migrate database` workflow from `main`. The workflow
and GCP trust policy both bind that approval to immutable actor ID `130847618`.
The job refuses any other actor, ref, or rerun. It rechecks that the dispatched
commit is still current `main`, and requires a successful push-triggered CI run
for the exact SHA before loading the private dependency credential or installing
dependencies, then repeats the gate immediately before authenticating to GCP.

After approval, GitHub exchanges its OIDC token for the dedicated Cloud SQL
migrator identity. The job starts the pinned Cloud SQL Auth Proxy, installs the
locked API environment, runs `scripts/migrate.py`, and requires
`migrations_report.py` to report the repository head with zero pending
migrations. Migration workflows are serialized and an in-progress migration is
never cancelled. Alembic also holds a PostgreSQL session advisory lock, so
operator and workflow invocations cannot migrate the database concurrently.

The trust policy binds the immutable actor, repository, and owner IDs and the
repository's immutable OIDC subject prefix. It also requires a manual dispatch,
the direct workflow's `workflow_ref` from `main`, and the exact environment, so
a repository rename or recycled name does not transfer migration authority.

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

Wait for `CI` on the current `main` commit to pass. Open **Actions → Migrate
database → Run workflow**, select `main`, inspect that commit's migrations, and
dispatch it. The job summary records the ordered migration chain and must end
with the repository head and `0 pending`.

If `main` moved before dispatch execution, the job fails before GCP
authentication. Wait for CI on the newer commit and dispatch a new run. Do not
rerun the stale job.
If Alembic fails, leave application deployment stopped, inspect the migration
and proxy diagnostics, and use the migration's tested recovery procedure before
retrying.

Keep migrations bounded to schema and small data changes. Run large backfills
as resumable application jobs before or after the schema migration rather than
holding the migration runner indefinitely.
