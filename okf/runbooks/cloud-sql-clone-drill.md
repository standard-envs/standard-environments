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
  - resource: "scripts/cloud_sql_clone_drill_check.py"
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
deletion protection and connector enforcement from its source. The source also sets
`log_lock_waits = on` (STA-399); the drill's checks read restored rows, not that flag.
On 2026-12-03 Cloud SQL ran a `BACKUP_VOLUME` operation on each clone, and each clone
operation ended a few seconds after it.

## 3. Log in to the clone only

The [check program](#6-the-check-program), `scripts/cloud_sql_clone_drill_check.py`, makes
both logins through the SQL Admin API on the clone, with a password it generates and never
prints:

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
(`gcloud secrets versions access latest --secret=ge-litellm-poc-master-key --project=$P --account=$A`),
keeps it in memory only, and drops it at exit. The gateway sets no `LITELLM_SALT_KEY`, so the
pinned LiteLLM (1.109.0, `infra/litellm/pyproject.toml`) encrypts with the master key.
Every string value in `LiteLLM_CredentialsTable.credential_values` and
`LiteLLM_ProxyModelTable.litellm_params` goes through LiteLLM's own
`litellm.proxy.common_utils.encrypt_decrypt_utils.decrypt_if_encrypted_with(value, key)`,
which returns nothing for a wrong key or a plaintext value. The legacy cipher needs
`nacl`, so the root dev group pins `pynacl==1.6.2` (the gateway lock's version) and
`uv.lock` holds its hashes. The check also counts `_prisma_migrations`, the
`ge-sk-cred-*` saved-key rows and `LiteLLM_VerificationToken`. It compares the newest of
`LiteLLM_SpendLogs."startTime"` and the credentials and verification-token tables'
`updated_at` against the restore point.

**App.** The check prints `alembic_version` (all rows of `"public".alembic_version`
sorted and comma-joined, covering both one-head and two-chain states) and the database list.
For combined two-chain releases, the operator compares the version with the assembled
migration tree's sorted effective heads (`uv run python -m ge_api.db.schema_revision
<staged-migrations-dir>`, or `uv run alembic heads` on public-only checkouts), which
matches only when no migration merged after the restore point, and checks that the
databases `ge`, `temporal`, `temporal_visibility` and `alert_triage` exist. The check counts the tables in `public`
and prints each one's row estimate from `pg_class.reltuples`, because the statistics views
read zero on a fresh clone. It finds the newest `max(created_at)` over every table that has
the column. The newest-row result covers only tables with a timestamp; at the time of the
December 3 drill, `session_revocations` had none. STA-359 adds one (see the recovery
procedure below).

### Reconcile session revocations before a recovered app accepts traffic (STA-359)

The app's `session_revocations.created_at` records the inserting transaction's start
time, not the WorkOS event time or the transaction commit time.
The migration assigns its own time to pre-existing rows; duplicate deliveries
leave the original row and timestamp intact. A timestamp comparison gives a diagnostic count of recorded times, not the
recovery gap or the set of rows to replay.

1. Use the [cutover fences](cloud-sql-database-cutover.md) to stop API, worker, Zero,
   webhook and contributor writers. Keep the source/other current authority intact.
   With an authorized reader on that source, export the complete revocation set
   to a new private, encrypted recovery directory, after writers have stopped. Connect
   to the named source explicitly and verify the connection before reading.
   In psql with `ON_ERROR_STOP` enabled, run the following (file paths are examples;
   set the directory permissions to 0700 and use a restrictive umask):

   ```sql
   SET TIME ZONE 'UTC';
   \copy (SELECT provider, session_id, created_at FROM public.session_revocations) TO '/protected/recovery/revocations.csv' WITH (FORMAT csv)
   SELECT count(*) FROM public.session_revocations;
   ```

   If the authority predates the timestamp migration, export the same pairs with
   the capture time in place of `created_at` and record that provenance. Do not
   print or log the session identifiers. Preserve the count with the file.
2. Restore to an isolated target, verify its database identity and apply Alembic
   migrations to the current head through the existing operator migration path.
   Use a privileged target-only session; keep every service and contributor
   disconnected. Load the private file into a temporary table and check the
   count matches the source capture before committing the union:

   ```sql
   \set ON_ERROR_STOP on
   BEGIN;
   CREATE TEMP TABLE recovered_revocations (
       provider text NOT NULL,
       session_id text NOT NULL,
       created_at timestamptz NOT NULL,
       PRIMARY KEY (provider, session_id)
   ) ON COMMIT DROP;
   \copy recovered_revocations FROM '/protected/recovery/revocations.csv' WITH (FORMAT csv)
   SELECT count(*) FROM recovered_revocations;
   -- Indicative only: migration-time backfills do not measure the recovery gap.
   SELECT count(*) AS recorded_at_or_after_point
   FROM recovered_revocations WHERE created_at >= :'restore_point'::timestamptz;
   INSERT INTO public.session_revocations (provider, session_id, created_at)
   SELECT provider, session_id, created_at FROM recovered_revocations
   ON CONFLICT (provider, session_id) DO NOTHING;
   SELECT count(*) AS missing
   FROM recovered_revocations AS r
   WHERE NOT EXISTS (
       SELECT 1 FROM public.session_revocations AS s
       WHERE s.provider = r.provider AND s.session_id = r.session_id
   );
   ```

   Supply `restore_point` as a psql variable with the recorded zoned timestamp before running the SQL.
   If the captured count matches and `missing` is zero, commit; otherwise roll
   back and investigate. Re-runs do not overwrite a denial or its timestamp.
   Include every captured pair, even if its timestamp precedes the point: an
   insert can have started before that point and committed after it, and historical
   timestamps are not known for backfilled rows.
3. Never copy a later `session_revocation_cursors` value into the target. With
   the restored cursor, run the existing
   [one-pass WorkOS identity reconciliation](workos-identity-lifecycle.md)
   against the isolated database and the correct provider environment (not the
   live database). It drains revocations and deletions and fills missing profiles.
   Establish that the current WorkOS feed covers the gap through the recovery
   fence; an empty page by itself does not establish that an old cursor's history
   is still available. If the source/another authoritative capture or the feed
   coverage is unavailable, do not release the fence.
4. Verify a revoked test session from after the restore point is refused by the
   isolated app's normal principal lookup, including a fresh sign-in path; verify
   an unrelated provider/session is not denied by that row. Retain only counts,
   the restore point, coverage/provenance, negative authorization result and
   operator sign-off. Protect the CSV like the database dump and remove it per
   the operator's recovery artifact retention policy.

This recovers session denials only. The wider gateway recovery requirements
(credential revocations, disabled users, cancelled runs and expired grants,
secrets and sign-off) still apply; do not open production traffic on the basis
of this step alone.

## 5. Delete

Check the name before each write. Delete only a name that ends in `-drill-<mmdd>`.

```sh
gcloud sql instances patch <inst>-drill-<mmdd> --no-deletion-protection --project=$P --account=$A --quiet
gcloud sql instances delete <inst>-drill-<mmdd> --project=$P --account=$A --quiet
gcloud sql instances list --project=$P --account=$A --filter="name~drill" --format="value(name)"   # prints nothing
```

## Independent export rehearsal (STA-359)

The in-project clone drill does not prove recovery from another project.
The [independent export proposal](nightly-database-dumps.md#independent-cloud-sql-exports-sta-359)
describes the separate bucket, operator-owned Terraform and the three logical
database exports. Dave must provision the independently owned destination
and obtain a verified isolated import before this recovery path is accepted.

## 6. The check program

`scripts/cloud_sql_clone_drill_check.py` sets the clone-only password and runs the checks.
Run it from the repository root, whose locked environment has the Cloud SQL connector,
`asyncpg`, LiteLLM 1.109.0 and PyNaCl 1.6.2. `--locked` refuses to run when `uv.lock` is
out of date, so the process that holds the master key imports only hash-locked packages:

```sh
uv run --locked python -I scripts/cloud_sql_clone_drill_check.py gateway $P $A ge-litellm-poc-pg-drill-<mmdd> "$T"
uv run --locked python -I scripts/cloud_sql_clone_drill_check.py app $P $A ge-dev-pg-drill-<mmdd> "$T"
```

Before it calls anything, it refuses a clone that is not its own check's live instance
plus `-drill-<mmdd>` with a real month and day, so `gateway` never touches the app clone,
and it refuses a restore point without a zone. It reads the clone's connection name from
`gcloud sql instances describe` and prints one JSON object of counts and timestamps. It
prints what it read. `first_query_at_s` is the seconds from the start of the run until the
first connection opened, and a reconnect after the read grant leaves it unchanged. The app
check then exits non-zero when it cannot read
`"public".alembic_version` or finds no revision in it. It runs the read grant only on a
permission error: a missing table exits without one, and a refused grant or a reconnect
that did not help exits too. The gateway check exits non-zero when any stored value fails
to decrypt or there is none to decrypt. The app's Alembic env sets no
`version_table_schema`, so the check reads the version from `public` only.
`cli/tests/test_cloud_sql_clone_drill_check.py` tests each refusal, the reconnect, the
login's create-or-reset, the decrypt counts and every failure.

The 2026-12-03 run used an earlier copy of the program. These things have changed since:

- The name check was fixed to `-drill-1203`, and now takes any real `-drill-<mmdd>` of the
  check's own instance.
- An unreadable `alembic_version`, or a gateway value that did not decrypt, printed JSON
  with exit code 0, and now exits non-zero.
- An empty `alembic_version` passed, and now exits non-zero.
- The app check read `alembic_version` from the first schema that had one, and now reads
  `public` only. A missing table ran the read grant and reconnected, and now exits
  without a grant.
- The app check printed only the ten largest tables, and now prints every table.
- PyNaCl came from `uv run --with`, outside the lock, and is now pinned and hash-locked
  in the root environment.
- A 30 s per-table statement timeout and a 600 s wait on the password change were removed.
  No table and no wait came near them.

## 2026-12-03 results

| | Gateway | App |
| --- | --- | --- |
| Restore point | 20:49:00Z | 21:00:00Z |
| Newest backup before the point | 12-03 13:00 automated, SUCCESSFUL | 12-03 07:00 automated, SUCCESSFUL |
| Clone operation | 20:54:53Z to 21:27:05Z, **32 min 12 s** | 21:05:17Z to 21:21:41Z, **16 min 24 s** |
| Checks | 8 s | 14 s |
| RTO (clone call to checks passed) | **32 min 51 s** | **18 min 8 s**, about a minute of it a script fix |
| Log lag at the 20:54:34Z read (RPO) | 2 min 41 s | 54 s |
| Newest restored row | 20:42:25.9Z, none after the point in spend logs, credentials or tokens | 20:42:23.6Z, none after the point in the 96 tables with `created_at` |

- Gateway: 225 `_prisma_migrations` rows. 11 credentials rows, 8 of them saved keys.
  **18 of 18 credential values decrypt** (saved keys 15 of 15), and **1,098 of 1,098
  model parameter values decrypt** across 366 model rows, all under master key
  version 1 (created 2026-09-03, the only version). 12 verification tokens.
- App: Alembic head `a4c8f1d27b93`, the same as main's `alembic heads` when compared
  by hand. Six databases, 325 tables in `public`. 96 tables have `created_at`, and all
  were read under the run's 30 s per-table timeout. Tables without a timestamp, `session_revocations` among
  them, were not checked for rows lost after the point.
- The gateway clone took twice as long as the app clone, although the gateway database
  is far smaller and its newest backup was about 8 hours before the restore point
  against the app's 14. The drill did not find why. The gateway's db-f1-micro tier and
  HDD disk are the slower of the two.
- Deletes: the app clone 21:23:50Z to 21:26:08Z, the gateway clone 21:27:51Z to
  21:30:09Z, each with its inherited deletion protection turned off first. The final
  `list` printed no drill instance, and both live instances read `RUNNABLE`.

The drill used real rows and printed counts only. It did not start the API, workers
or gateway against a clone. It did not exercise reconciliation before a restored
service takes traffic (item 4 of the gateway's
[recovery rehearsal requirements](platform-gateway-cloud-run.md#recovery-rehearsal-requirements)),
and it did not copy backups out of the project. Both were deferred on STA-99.
