# GE control-plane infrastructure

This root owns the hosted GE control plane. It does not own LiteLLM. GE and
LiteLLM must always use separate Cloud SQL instances, state roots, identities,
backups, and maintenance lifecycles.

The first slice creates only the development GE database:

- instance `ge-dev-pg`, PostgreSQL 18 Enterprise, `us-east1`;
- zonal `db-custom-2-13312` (13 GiB, raised from 8 GiB on 2026-10-28) with 20 GiB SSD and automatic growth;
- daily backups, seven-day backup retention, and seven-day PITR;
- connector-only encrypted access and IAM database authentication;
- GCP and Terraform deletion protection;
- separate runtime and migrator service accounts.

No configuration in this root references `ge-litellm-poc-pg`.

## Plan without creating resources

```sh
mise run control-plane:tf:init
mise run control-plane:tf:validate
mise run control-plane:tf:plan
```

`backend.hcl` names the existing state bucket; Terraform uses the independent
`control-plane/dev` prefix. Review `ge-dev.tfplan` and merge: Deploy's
`terraform` job applies this root on every merge (`infra/terraform-roots.toml`)
and turns red when a fresh plan still shows changes. The confirmed
`mise run control-plane:tf:apply` (with
`GE_CONTROL_PLANE_APPLY_CONFIRM=create-ge-dev-pg`) is only for bringing up a new
project before Deploy can reach it.

Exercise the complete data path locally before any cloud operation:

```sh
mise run control-plane:db:test-transfer
```

The task creates and removes a disposable PostgreSQL 18 cluster with no TCP
listener; its private Unix socket lives inside the mode-700 cluster directory.
It verifies copy integrity, runtime least privilege, enforced source fencing,
and complete snapshot rollback, including removal of archive-absent objects.

## Operator connection through automatic IAM authentication

Application services use the in-process Cloud SQL connector; new developers
follow [Contributing](../../CONTRIBUTING.md). The proxy procedure below is for
operator cutover, migration and libpq verification work.

After apply, resolve the non-secret Terraform outputs while still using the
operator identity. Then impersonate the migrator and start the pinned proxy:

```sh
mise run control-plane:db:prepare
# shellcheck disable=SC1091
source infra/control-plane/dev/.terraform/ge-cloud-sql-target.env
gcloud auth application-default login \
  --impersonate-service-account="${GE_DB_MIGRATOR_SERVICE_ACCOUNT}"
mise run control-plane:db:proxy
```

Mise is locked to the committed per-platform URLs and SHA-256 digests in
`mise.lock`; an install refuses an unresolved tool. The proxy binds only a
mode-700, per-user Unix-socket directory and writes a private identity record
containing its PID, socket root, and prepared instance connection name. The
cutover and rollback commands refuse a stale proxy or one that is not bound to
the exact protected `general-envs-poc-20260824:us-east1:ge-dev-pg` target.
Generate correctly percent-encoded API URLs
and libpq settings without a static password:

```sh
mise run control-plane:db:env
# Review the output, then export those exact values in the cutover shell.
```

The cutover requires PostgreSQL 18 `pg_dump` and `pg_restore` clients, matching
the target major, and refuses a source server newer than the target.

## Offline development cutover

Stop the API, every worker, and the orchestrator before running the cutover.
The command uses the physical data directory and database OID to reject the
same database even when source and target use different listeners. It refuses
any other source session, and requires an exact confirmation value. It blocks ordinary
source connections and defaults transactions read-only while the privileged
offline dump identity remains connected. It also revokes target runtime
connections before taking the rollback snapshot. Before destructive work, it
requires the migrator to inherit ownership of both `ge` and `public`; Cloud SQL
API-created databases are owned by `cloudsqlsuperuser`, which Terraform grants
to only the migrator identity. The restore replaces the target public schema
and loads the archive in one transaction, applies Alembic, verifies table
counts and deterministic content fingerprints (including float rendering),
sequence values and `is_called` state,
database locale/provider compatibility, Alembic revision,
constraints, and indexes, and only then grants runtime access.

```sh
# Keep this URI password-free. Use peer/IAM auth or a mode-600 PGPASSFILE.
export SOURCE_DATABASE_URL
export GE_DB_CUTOVER_ARTIFACT_ROOT='/absolute/path/on/encrypted-storage'
export GE_DB_ARTIFACT_ROOT_CONFIRMED_ENCRYPTED=1
export GE_DB_CUTOVER_CONFIRM=replace-ge-dev-target
mise run control-plane:db:cutover
```

The artifact root must be an explicitly selected absolute directory on
encrypted storage and outside the repository; the command never falls back to
`/tmp`. It prints the
protected directory holding both the source dump and
the pre-cutover target snapshot. It retains them by default for rollback;
`DELETE_CUTOVER_DUMPS_AFTER_SUCCESS=1` removes them after successful
verification. Dumps contain platform data and must never be committed.

After verification, restart the API with the runtime service account's proxy
and `GE_API_DATABASE_URL` using its matching IAM database username. Never run
the application through the migrator identity.

The complete rehearsal, cutover, runtime switch, evidence, and executable
rollback procedure is in `okf/runbooks/cloud-sql-database-cutover.md`.

## Approved schema migrations

After the one-time cutover, the repository owner can manually dispatch the
`Migrate database` workflow after successful `main` CI. The workload identity
provider binds the immutable owner actor, repository and owner IDs, the manual
event, workflow path on `main`, and `database-migration-dev` environment before
the job can exchange GitHub OIDC for the migrator service account.

Apply the reviewed Terraform additions and configure the protected GitHub
Environment before enabling the workflow marker. The setup variables, approval
sequence, stale-commit behavior, and revision checks are documented in
`okf/runbooks/approved-database-migrations.md`.

## Production split

Production gets a new root, backend prefix, regional instance, and identities.
The development instance remains development; it is never renamed, promoted,
or shared with production or LiteLLM.
