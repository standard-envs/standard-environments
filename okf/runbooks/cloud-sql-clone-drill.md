---
type: runbook
title: "Cloud SQL Point-in-Time Clone Drill"
description: "Restore the GE and LiteLLM gateway databases into temporary point-in-time clones, prove the restored rows and the gateway's encrypted keys read back, time the restore, and delete the clones; with the 2026-12-03 results."
resource: "infra/control-plane/modules/cloud-sql/main.tf"
tags:
  - runbook
  - gcp
  - cloud-sql
  - database
  - backup
  - recovery
timestamp: "2026-12-03T21:40:00Z"
status: draft
sources:
  - resource: "infra/control-plane/modules/cloud-sql/main.tf"
  - resource: "infra/litellm/gcp/main.tf"
  - resource: "infra/litellm/pyproject.toml"
  - resource: "infra/litellm/callbacks/ge_callbacks.py"
covers: []
stale_after: "2027-06-03"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/platform-gateway-cloud-run.md"
  - "okf/architectures/platform-gateway.md"
  - "okf/runbooks/nightly-database-dumps.md"
depends_on:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/platform-gateway-cloud-run.md"
implements: []
supersedes: []
---

# Cloud SQL Point-in-Time Clone Drill

A point-in-time clone restores the newest backup taken before the chosen minute into a
new instance, then replays the transaction log up to that minute. So one clone tests
both the backup and the log. The drill clones each database, logs in to the clone only,
checks what came back, times it, and deletes the clone. Nothing writes to a live
instance. The live ones get `describe` and `list` reads, and Cloud SQL records a clone
operation against the source.

| Database | Live instance | Clone | Tier, disk |
| --- | --- | --- | --- |
| GE app | `ge-dev-pg` (Postgres 18) | `ge-dev-pg-drill-<mmdd>` | db-custom-2-13312, 20 GB SSD |
| LiteLLM gateway | `ge-litellm-poc-pg` (Postgres 16) | `ge-litellm-poc-pg-drill-<mmdd>` | db-f1-micro, 10 GB HDD |

Both are in project `general-envs-poc-20260824`, region `us-east1`. Both enforce the
Cloud SQL connector, so the checks connect through the Cloud SQL Python connector
(`cloud-sql-python-connector`, already in the root environment) with `asyncpg`.

## 1. Account and live reads

Use an operator account that can read Cloud SQL in the project, and pass it as
`--account=$A` on every command rather than changing gcloud's config. On 2026-12-03 the
first local account was refused even `describe` ("no instance found or not
authorized"), and the second worked.

```sh
P=general-envs-poc-20260824
gcloud sql instances describe <inst> --project=$P --account=$A \
  --format="yaml(state,databaseVersion,settings.tier,settings.backupConfiguration,settings.deletionProtectionEnabled,settings.connectorEnforcement)"
gcloud sql backups list --instance=<inst> --project=$P --account=$A --limit=2
gcloud sql instances get-latest-recovery-time <inst> --project=$P --account=$A
gcloud sql users list --instance=<inst> --project=$P --account=$A --format="value(name,type)"
```

The restore point must sit between `earliestRecoveryTime` and `latestRecoveryTime`.

## 2. Clone

```sh
T=$(date -u -v-5M +%Y-%m-%dT%H:%M:00Z)   # five minutes ago, inside the window
gcloud sql instances clone <inst> <inst>-drill-<mmdd> --point-in-time="$T" \
  --project=$P --account=$A --async --format="value(name)"
gcloud sql operations wait <operation> --project=$P --account=$A --timeout=unlimited
gcloud sql operations list --instance=<inst>-drill-<mmdd> --project=$P --account=$A --limit=3
```

Pass `--async` and wait on the operation. Without it, gcloud stops waiting after
600 s and exits 1 ("taking longer than expected") while the clone keeps running. The
clone operation's start and end times are the restore time. A clone inherits
deletion protection and connector enforcement from its source. On 2026-12-03 Cloud SQL
ran a `BACKUP_VOLUME` operation on each clone, and each clone operation ended a few
seconds after it.

## 3. Log in to the clone only

The check process makes both logins through the SQL Admin API on the clone, with a
password it generates and never prints:

- Gateway: set a password on the existing `litellm` user, which owns the LiteLLM
  tables (`PUT .../instances/<clone>/users?name=litellm`).
- App: create `drill_reader` (`POST .../instances/<clone>/users`). It joins
  `cloudsqlsuperuser`, but the app tables belong to the migrator, so the check runs
  `GRANT pg_read_all_data TO CURRENT_USER` on the clone, which Cloud SQL allows.
  Name the schema in app queries (`"public".alembic_version`). On 2026-12-03 the
  unqualified name raised `UndefinedTableError` before the grant.

Neither impersonates a service account. The check passes the operator's access token
(`gcloud auth print-access-token --account=$A`) to the connector as
`google.oauth2.credentials.Credentials(token=...)`, with `refresh_strategy="lazy"`.

## 4. Checks

Every check is a `SELECT`, and every output is a count or a timestamp.

**Gateway.** The check reads the master key inside its own process
(`gcloud secrets versions access latest --secret=ge-litellm-poc-master-key`), keeps it
in memory only, and drops it at exit. The gateway sets no `LITELLM_SALT_KEY`, so the
pinned LiteLLM (1.109.0, `infra/litellm/pyproject.toml`) encrypts with the master key.
Every string value in `LiteLLM_CredentialsTable.credential_values` and
`LiteLLM_ProxyModelTable.litellm_params` goes through LiteLLM's own
`litellm.proxy.common_utils.encrypt_decrypt_utils.decrypt_if_encrypted_with(value, key)`,
which returns nothing for a wrong key or a plaintext value. Run it with
`uv run --with pynacl==1.6.2` (the gateway lock's version), because the legacy cipher
needs `nacl`. The check also counts `_prisma_migrations`, the `ge-sk-cred-*` saved-key
rows and `LiteLLM_VerificationToken`. It compares the newest of
`LiteLLM_SpendLogs."startTime"` and the credentials and verification-token tables'
`updated_at` against the restore point.

**App.** The check confirms `alembic_version` equals `alembic heads` on main and that
the databases `ge`, `temporal`, `temporal_visibility` and `alert_triage` exist. It counts
the tables in `public` and lists the ten largest by `pg_class.reltuples`, because the
statistics views read zero on a fresh clone. It finds the newest `max(created_at)` over every
table that has the column, with a 30 s statement timeout per table.

## 5. Delete

Check the name before each write. Delete only a name that ends in `-drill-<mmdd>`.

```sh
gcloud sql instances patch <inst>-drill-<mmdd> --no-deletion-protection --project=$P --account=$A --quiet
gcloud sql instances delete <inst>-drill-<mmdd> --project=$P --account=$A --quiet
gcloud sql instances list --project=$P --account=$A --filter="name~drill" --format="value(name)"   # prints nothing
```

## 2026-12-03 results

| | Gateway | App |
| --- | --- | --- |
| Restore point | 20:49:00Z | 21:00:00Z |
| Newest backup before the point | 12-03 13:00 automated, SUCCESSFUL | 12-03 07:00 automated, SUCCESSFUL |
| Clone operation | 20:54:53Z to 21:27:05Z, **32 min 12 s** | 21:05:17Z to 21:21:41Z, **16 min 24 s** |
| Checks | 8 s | 14 s |
| RTO (clone call to checks passed) | **32 min 51 s** | **18 min 8 s**, about a minute of it a script fix |
| Log lag at the 20:54:34Z read (RPO) | 2 min 41 s | 54 s |
| Newest restored row | 20:42:25.9Z, nothing after the point | 20:42:23.6Z, nothing after the point |

- Gateway: 225 `_prisma_migrations` rows. 11 credentials rows, 8 of them saved keys.
  **18 of 18 credential values decrypt** (saved keys 15 of 15), and **1,098 of 1,098
  model parameter values decrypt** across 366 model rows, all under master key
  version 1 (created 2026-09-03, the only version). 12 verification tokens.
- App: Alembic head `a4c8f1d27b93`, the same as main. Six databases, 325 tables in
  `public`. 96 tables have `created_at`, and all were read within the timeout.
- The gateway clone took twice as long as the app clone, although the gateway database
  is far smaller and its newest backup was about 8 hours before the restore point
  against the app's 14. The drill did not find why. The gateway's db-f1-micro tier and
  HDD disk are the slower of the two.
- Deletes: the app clone 21:23:50Z to 21:26:08Z, the gateway clone 21:27:51Z to
  21:30:09Z, each with its inherited deletion protection turned off first. The final
  `list` printed no drill instance, and both live instances read `RUNNABLE`.

The drill used real rows and printed counts only. It did not start the API, workers
or gateway against a clone. It did not reconcile revocations before a restored
service takes traffic (item 4 of the gateway's
[recovery rehearsal requirements](platform-gateway-cloud-run.md#recovery-rehearsal-requirements)),
and it did not copy backups out of the project. Both were deferred on STA-99.
