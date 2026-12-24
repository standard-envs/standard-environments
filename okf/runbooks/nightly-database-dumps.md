---
type: runbook
title: "Nightly Database Dumps"
description: "Install, check and restore from the nightly local backup on the operator's Mac: a verified pg_dump of ge, a hash-verified copy of the CAS, and a mirror of the batch bucket's jobs/ run data and its leftover skill2env/ prefix."
resource: "infra/db-dumps/dump.sh"
tags:
  - runbook
  - gcp
  - cloud-sql
  - database
  - backup
timestamp: "2026-10-11T17:38:32Z"
status: draft
sources:
  - resource: "infra/control-plane/dev/db_dumps.tf"
  - resource: "infra/control-plane/scripts/grant_db_dump.sql"
  - resource: "infra/db-dumps/nightly.sh"
  - resource: "infra/db-dumps/install-backup-agent.sh"
  - resource: "infra/db-dumps/cloud-sql-export.sh"
  - resource: "infra/cloud-sql-backups/main.tf"
covers:
  - "infra/db-dumps/**"
  - "infra/cloud-sql-backups/**"
  - "scripts/build_hosted_image.py"
  - "mise.toml"
  - "infra/control-plane/dev/db_dumps.tf"
  - "infra/control-plane/scripts/grant_db_dump.sql"
verified:
  by: "claude/in-app-plugins"
  at: "2026-10-11T17:38:32Z"
  details: "Attestation only (in-app plugins, 2026-10-11): no text changes; the image stage adds plugin files and the migration adds plugin_settings and analysis columns, all inside the dumped database. Earlier: "
  method: "Searched for the image and table lists; the dump takes the whole database, so the new table needs no step. Not re-read otherwise. Earlier: Attestation only (web dev install before start, 2026-10-06): mise.toml changes only its web task; this note's mise commands (control-plane:tf, control-plane:db:env, db-dumps:install, db-dumps:run, db-dumps:restore) do not include it. Earlier: Attestation only (web dev restart on HEAD move, 2026-10-06): mise.toml changes only its web task; listed this note's mise commands (control-plane:tf, control-plane:db:env, db-dumps:install, db-dumps:run, db-dumps:restore) and none is the web task. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; mise.toml changed the migrator proxy's socket default (control-plane:db:proxy), not the dump task this note describes. No OS temp folder in tooling (2026-10-05): the mise.toml diff is two lines in control-plane:db:proxy; the dump task is untouched. Earlier: Read the note's build_hosted_image passages; they cover the control-plane image, harbor wheels or backups, not _stage_web. Earlier: Read against infra/db-dumps/{nightly,install-backup-agent}.sh on the final tree; test_db_backup_agent_script (63 tests) and test_db_dump_script (15 tests) all pass under macOS /bin/bash 3.2 (78 passed); a no-clobber mutant fails the mirror replacement test; batch bucket listing 2026-10-05: jobs/ 39,196 objects 0.2 GiB, skill2env/ 4 objects. Earlier: Read against infra/db-dumps/{nightly,install-backup-agent}.sh on the final tree; test_db_backup_agent_script (62 tests) and test_db_dump_script (15 tests) all pass under macOS /bin/bash 3.2 (77 passed); a no-clobber mutant fails the mirror replacement test; batch bucket listing 2026-10-05: jobs/ 39,196 objects 0.2 GiB, skill2env/ 4 objects. Earlier: Read against infra/db-dumps/{nightly,install-backup-agent}.sh on the final tree; test_db_backup_agent_script (60 tests) and test_db_dump_script (15 tests) all pass under macOS /bin/bash 3.2 (75 passed); a no-clobber mutant fails the mirror replacement test; batch bucket listing 2026-10-05: jobs/ 39,196 objects 0.2 GiB, skill2env/ 4 objects. Earlier: Read against infra/db-dumps/{nightly,install-backup-agent}.sh on the final tree; test_db_backup_agent_script (58 tests collected in 0.02s) and test_db_dump_script (15 tests collected in 0.01s) all pass under macOS /bin/bash 3.2 (73 passed); a no-clobber mutant fails the mirror replacement test; batch bucket listing 2026-10-05: jobs/ 39,196 objects 0.2 GiB, skill2env/ 4 objects. Earlier: Read against infra/db-dumps/{nightly,install-backup-agent}.sh; mirror tests (as-is copy after the CAS, failed mirror alert, floor, missing folder, installer default, malformed spec, reinstall keeps mirrors) red then green; 67 passed under bash 3.2; batch bucket listing 2026-10-05: jobs/ 39,196 objects 0.2 GiB, skill2env/ 4 objects. Earlier: Read against infra/db-dumps/nightly.sh; repair-whatever-rsync-prints and failed-inventory tests red then green; 61 passed under bash 3.2; real objects list on one CAS prefix is tab-separated name, size, creation time; end to end: truncated copy repaired, touched copy restamped, next night clean. Earlier: Read against infra/db-dumps/nightly.sh; test_first_copies_are_checked_whatever_the_disk_clock_records and the killed-run test red then green; 59 passed under bash 3.2; real end to end on one CAS prefix: copy, repair, quiet night, no leftover lists. Earlier: Read against infra/db-dumps/{nightly,dump}.sh; whatever-gcloud-prints, killed-run marker, cleanup-before-floor and pg_dump lock-timeout tests red then green; 58 passed under bash 3.2; real gcloud copy of 19 objects: mtime backdated to Aug 29, ctime now, all 19 newer than the marker; BSD find -newercm separates files within one second when the marker is outside the tree. Earlier: Read against infra/db-dumps/{nightly,install-backup-agent}.sh; reinstall, bad-hour, stopped-run, copier-lock and repair-floor tests red then green; 54 passed under bash 3.2; real end-to-end on one CAS prefix still copies and repairs. Earlier: Read against mise.toml control-plane:tf:apply (refuses without the confirm value) and infra/db-dumps/install-backup-agent.sh; test_a_mistyped_floor_is_refused_before_installing red then green; 48 passed under bash 3.2. Earlier: Read against infra/db-dumps/install-backup-agent.sh and infra/control-plane/dev/db_dumps.tf (google_service_account_iam_member.db_dump_operator); test_the_agent_keeps_the_free_space_floor_chosen_at_install red then green; 46 passed under bash 3.2. Earlier: Read against infra/db-dumps/nightly.sh; test_free_space_that_cannot_be_read_skips_the_copy and test_a_copy_that_runs_the_disk_low_is_stopped_and_alerts red then green; 45 passed under bash 3.2; end to end with real df and gcloud on one CAS prefix: default floor copied 19 objects, a 5000 GiB floor skipped with 2289 GiB free. Earlier: Read against infra/db-dumps/nightly.sh; test_a_low_disk_skips_the_cas_copy_and_alerts red then green, test_enough_disk_copies_as_usual green; 43 passed under bash 3.2; real df -k on this Mac read 2289 GiB free and a 5000 GiB floor skipped the copy. Earlier: Read against infra/db-dumps/nightly.sh and install-backup-agent.sh (custom folders never created); test_an_equal_size_cloud_rewrite_is_reported_not_restamped red then green; 41 passed under bash 3.2. Earlier: Read against infra/db-dumps/nightly.sh; test_a_temporary_file_that_cannot_be_removed_fails_the_night and test_the_repair_list_never_travels_in_the_environment red then green; /usr/bin/find -delete on a read-only folder printed Permission denied and exited 0; 40 passed under bash 3.2. Earlier: Read against infra/db-dumps/nightly.sh; test_a_killed_repairs_temporary_file_is_cleaned_up red then green; 38 passed under bash 3.2. Earlier: Read against infra/db-dumps/{dump,nightly,install-backup-agent}.sh; test_gcloud_never_inherits_the_cas_lock red then green; 37 passed under bash 3.2; a scan of the three scripts finds no comment over two lines outside review notes and no undescribed function. Earlier: Read against infra/db-dumps/nightly.sh; fake-bucket tests for a bad first copy, a killed run's unchecked copy, another run's temporary file, the CAS lock and gcloud's error in the log, red then green (36 passed under bash 3.2); end to end with real gcloud on one CAS prefix: 19 first copies hashed, truncated copy repaired, next night clean, no leftover files. Earlier: Read against infra/db-dumps/nightly.sh; fake-bucket tests for changed cloud object, verified repair, bad cloud bytes, quiet next night and time drift, red then green (17 passed); end to end with real gcloud on gs://general-envs-poc-20260824-cas/sha256/00/04: truncated copy repaired and verified, drifted time restamped, next night clean; 19 of 19 sampled CAS objects hash to their names. Earlier: Read against infra/db-dumps/{dump,nightly,install-backup-agent}.sh; lock, post-swap SIGTERM, existing-folder 0700 and python3-on-PATH tests red then green (34 passed with restore); ADC step checked against cloud-sql-database-cutover.md section 2 (application-default login --impersonate-service-account). Earlier: Read against infra/db-dumps/{dump,nightly,install-backup-agent}.sh; test_a_run_killed_while_publishing_leaves_a_matching_pair fails on a two-mv publish and passes on the pointer swap; damaged-copy, private-copy and 0700-folder tests red then green (22 passed); a real CAS prefix probe: an unchanged second rsync copied 0 files and a truncated file was re-copied. Earlier: Read against infra/db-dumps/{dump,nightly,install-backup-agent,restore}.sh, db_dumps.tf, grant_db_dump.sql and mise.toml db-dumps tasks; test_db_dump_script (10, real PostgreSQL 18 cluster; 7 red on the old script) and test_db_backup_agent_script (8) green; terraform test 12 passed; live plan 1 add, 2 destroy (empty bucket and its IAM); live check: the dump role exists but grant_db_dump.sql was never applied (no SELECT). Earlier: Attestation only (parity lane C, 2026-09-30): build_hosted_image.py gained _stage_clis, called only from the control-plane staging; the db-dump row and staging this runbook uses are unchanged. Earlier: #533 second review (2026-09-29): the Alembic head is read from the finished dump, not a query before it (test_the_head_is_the_one_inside_the_dump), and the stale alert is a 2-hour lookback held 24 hours so a never-seen series waits a day (tftest assert on the stale duration), both red then green; the control-plane note links this runbook. Earlier: #533 review (2026-09-29): restore.sh refuses a non-loopback server (test_only_a_local_server_is_restored_into), the alert queries use local.db_dump_job_name (test_the_alerts_watch_the_job_terraform_names), step 2 expects one account; red then green. Earlier: Opus review (2026-09-29): a named db_dump_image now requires alert_email (tftest a_job_without_an_alert_address_is_refused); pull.sh takes its bucket only from the agent, which reads terraform output db_dump_bucket, prints gcloud's error on a failed copy and writes with umask 077; restore.sh and db-dumps:restore restore only into a new ge_test_* database; test_db_dump_pull_script and test_db_dump_restore_script red then green. Earlier: Written against db_dumps.tf, grant_db_dump.sql, infra/db-dumps/{dump,pull,install-pull-agent}.sh, images/db-dump/Dockerfile and the db-dump row in build_hosted_image.py. terraform test (15 runs, 6 new) passes; test_db_dump_script (10, on a throwaway PostgreSQL 18 cluster migrated to Alembic head with Cloud SQL's role names) and test_db_dump_pull_script (9) are red on main and green here. The image was built on beast without a push: pg_dump 18.4 (18.4-1.pgdg13+1), cloud-sql-proxy 2.25.0, uid 65532. One production dump taken read-only as the runtime user during planning was 50.6 MB (gzip) in 12 s and restored cleanly. Nothing applied: the bucket, job and grant do not exist yet."
  status: pass
stale_after: "2027-10-04"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/cloud-sql-database-cutover.md"
depends_on:
  - "okf/architectures/gcp-control-plane.md"
implements: []
supersedes: []
---

# Nightly Database Dumps

**Stopped on 2026-11-10 at the principal's word.** The agent is unloaded and disabled on the
Mac (`launchctl bootout` and `launchctl disable` on `com.general-environments.ge-backup`); its
plist, scripts and the copies under `~/Backups` are left in place. It was pulling about 23 GiB
a day out of the CAS bucket and a 6 GB dump out of Cloud SQL, both billed as internet transfer.
Cloud SQL's own backups and GCS soft delete are the recovery copies now. The rest of this note
describes the job as it ran, and how to install it again.

Every night at 04:00 local time a launchd agent on the operator's Mac runs
`infra/db-dumps/nightly.sh`. It does three things, and always tries all of them:

1. **Database:** `dump.sh` runs `pg_dump --format=custom` against `ge` on `ge-dev-pg` and keeps
   one dump, `~/Backups/ge-db/current/ge.dump`, with its manifest `current/ge.json` (size,
   SHA-256, table count, Alembic head read from the dump itself, schemas left out). The dump
   holds what the migrator owns. Schemas another role owns are left out and listed under
   `excluded_schemas`. Today that means zero-cache's replication state (`ge_display`,
   `ge_display_0`, `ge_display_0/cdc` and `ge_display_0/cvr`, owned by `ge-dev-zero`), which
   zero-cache creates again when it finds them missing. Publications are left out too:
   zero-cache creates its own, `infra/zero/bootstrap.py` creates the app's `ge_zero_display`
   from `publication.json`, and Zero's own lists tables the dump does not hold, which a
   restore could not add. Each night writes both into a
   new hidden generation folder; only after every check passes does one rename point `current`
   at it, so the dump and manifest always change together, and older generations are then
   removed. A run that fails or stops before the swap leaves the previous good pair in place;
   one that stops after it leaves tonight's pair. One run at a time holds the folder
   (`.ge-backup.lock`); a second refuses.

   When the migration installs `pg_stat_statements`, its `query_stats` schema holds only that extension.
   The dump carries it as `CREATE SCHEMA` and `CREATE EXTENSION`; the dump user needs no
   privileges on that schema.
   <!-- Review finding (pre-existing objects) shown invalid: Cloud SQL has no query_stats schema. -->
2. **Run data:** CAS objects under `gs://<project>-cas/sha256/` are named by their SHA-256
   (`staging/` holds in-flight uploads and is not copied). A first
   `gcloud storage rsync --recursive --no-clobber` into `~/Backups/ge-cas/sha256` copies objects
   the Mac lacks and never replaces a file; the tree is listed before the copy
   (`.ge-cas-before`) and again after, and every file new to the list is hashed, so the check
   depends on neither gcloud's output wording nor the drive's timestamp resolution. A fresh copy
   that does not hash to its name is removed and fails the night (a killed run leaves its list, so
   its copies are checked the next night). The baseline is published after its listing succeeds;
   a failed listing or publication stops the CAS copy. `gcloud storage objects list --format=value(name,size,creation_time,generation)`
   then gives each object's size, creation time and generation. The repair pass checks
   local files whose size differs or whose timestamp differs by more than two seconds.
   A local file that still hashes to its name is kept
   (its time is restamped if only that drifted), and a changed cloud object fails the night
   with "differs from the verified local copy". A damaged local file is re-fetched, and replaced
   only when the new bytes hash to the name, through a temporary file of its own (one a killed
   run leaves behind is removed at the next start). One run at a time holds the folder. Silent same-size bit rot is not scanned for. Nothing good is ever
   deleted locally, so a mistaken cloud delete or rewrite stays recoverable here (checked end to
   end on a real prefix).

The run takes the CAS lock and clears leftover repair downloads first. Before and during the run-data copy, the night checks free space on its folder (`df -Pk`): under
50 GiB (`GE_BACKUP_MIN_FREE_GB`), or when the check itself fails, it skips or stops the copy and
notifies you, since CAS uploads are not size-capped per user and could otherwise fill the Mac.
Repairs require enough space above the floor for the full listed object while the old copy
stays in place. Both repairs and checks for timestamp drift fetch the listed generation
with `gcloud storage cp` using the object's `#<generation>` suffix. If that generation disappears
after listing, the agent keeps the local file unchanged and reports a failed CAS copy.
The agent samples free space during the repair pass at the copy interval
(`GE_BACKUP_SPACE_CHECK_SECONDS`, default 10 seconds) and checks it again when each download
ends. A failed check stops repairs and leaves the previous copy in place.
If TERM, INT or HUP arrives while a CAS copy, repair or mirror starts, the agent remembers
the stop until it has the child PID. It sends TERM to the child and waits for it to exit
before releasing the lock. The repair worker forwards TERM to its download process group.

3. **Mirrors:** each `bucket/prefix` in `GE_BACKUP_MIRRORS` is copied as-is with
   `gcloud storage rsync --recursive` into `~/Backups/ge-mirror/<bucket>/<prefix>`. The installer
   defaults it to `<project>-batch/jobs` and `<project>-batch/skill2env`: `jobs/<job_id>/` is the
   run data every GCP Batch run's handle and `artifact_ref` point at (manifests, done markers,
   live transcript batches; 39,196 objects, 0.2 GiB on 2026-10-05) and exists nowhere else.
   Skill2Env wrote `skill2env/` and was removed on 2026-11-21 (#2571), so that second default is a
   leftover the installer still carries.
   These files are not named by their hash and some change while a run is live, so a newer cloud
   file replaces the local one; nothing is ever deleted locally. A running job's VM rewrites
   `agent/live/harbor.log.tail` every time its log changes (`live_relay.py`). gcloud spends about
   two minutes listing before it copies, so any job running during the copy replaces that file
   after the listing. gcloud then reports `ERROR: gs://...#<generation> not found: 404.` for the
   listed version. A newer version exists, and a later night copies the final one once the job
   ends. An admin purge that deletes a run during the copy produces the same 404; those files
   are gone from the cloud either way. A mirror whose only errors are these 404s therefore
   passes, and logs how many files were replaced or removed. Any other error fails it. The same free-space floor and lock apply, and a failed
   mirror is named in the notification.

Any failure raises a macOS notification ("GE backup failed") and is logged to
`~/Library/Logs/ge-backup.log`. There is no cloud copy of the dumps: Cloud SQL's own backups
(seven, plus seven days of point-in-time recovery) cover the cloud side and go with the project;
this Mac is the copy that survives that.

## What protects a dump

- Before replacing anything, `dump.sh` refuses a `pg_dump` whose major differs from the
  server's, a dump under 10 MB, a table-of-contents with fewer than 100 `TABLE DATA` entries or
  without `alembic_version`.
- It logs in as `ge-dev-db-dump`, an IAM database user with `SELECT` only
  (`grant_db_dump.sql`, plus default privileges on tables the migrator creates later). If the
  migrator owns a schema this user cannot read, the night still fails. The Mac
  reaches it through the pinned `cloud-sql-proxy` with `--impersonate-service-account`; only
  `operator_impersonator_member` holds Token Creator on that account (`db_dumps.tf`).
- Everything runs under `umask 077`: the dump (it holds user emails) and every copied CAS file
  are readable only by you, and the installer creates the three default folders (`ge-db`, `ge-cas`, `ge-mirror`) mode 0700. Work files sit
  beside the destination, never under `/tmp`; the proxy socket lives under `~/.cache` for the run.
- A destination folder that does not exist (an unmounted external drive) is never created:
  the run logs `destination ... is missing` and fails without writing to the boot disk.

## Install

0. Apply the control-plane Terraform once: it adds the Token Creator grant that lets your login
   act as the dump account, without which every dump fails at the proxy's impersonation. Read
   the plan before applying it:

   ```sh
   mise run control-plane:tf:plan
   GE_CONTROL_PLANE_APPLY_CONFIRM=create-ge-dev-pg mise run control-plane:tf:apply
   ```
1. Grant the dump user as the migrator, once: open the migrator connection as in section 2 of
   the [cutover runbook](cloud-sql-database-cutover.md) (`control-plane:db:prepare`, impersonate
   the migrator, `control-plane:db:proxy`), then in another terminal:

   ```sh
   eval "$(GE_DB_ENV_MODE=migrator mise run control-plane:db:env)"
   psql "$TARGET_DATABASE_URL" -v database_name=ge \
     -v dump_user=ge-dev-db-dump@general-envs-poc-20260824.iam \
     -v migrator_user=ge-dev-migrator@general-envs-poc-20260824.iam \
     -f infra/control-plane/scripts/grant_db_dump.sql
   ```

   Section 2 points your application-default credentials at the migrator; put them back with
   a plain `gcloud auth application-default login` before step 2, since only your own login may
   impersonate the dump account.
2. `mise run db-dumps:install` reads the instance, dump account and database user from
   `terraform output`, copies `dump.sh`, `libpq.sh` and `nightly.sh` to
   `~/Library/Application Support/ge-backup/` (a branch switch does not change what runs; rerun
   the install whenever you change a script), creates `~/Backups/ge-db`, `~/Backups/ge-cas` and `~/Backups/ge-mirror`,
   and loads `com.general-environments.ge-backup`. It needs `gcloud`, `cloud-sql-proxy` (from
   mise), `pg_dump`, `pg_restore`, `psql` and `python3` on PATH and refuses otherwise.
3. Run it once now with `mise run db-dumps:run`, then read `~/Library/Logs/ge-backup.log`.
   The first CAS copy downloads the whole bucket; later nights copy only new objects.

For an external drive, create its three folders first (the installer never creates a custom
folder, so a missing one fails every night), then install with all destinations set:

```sh
mkdir -m 700 /Volumes/<drive>/ge-db /Volumes/<drive>/ge-cas /Volumes/<drive>/ge-mirror
GE_DB_DUMP_DEST=/Volumes/<drive>/ge-db GE_BACKUP_CAS_DEST=/Volumes/<drive>/ge-cas \
  GE_BACKUP_MIRROR_DEST=/Volumes/<drive>/ge-mirror mise run db-dumps:install
```

A custom folder you type relative is written into the agent as an absolute path from the
directory the installer ran in, so the agent never depends on that directory. `mise run
db-dumps:install` runs it from the repository root, since the task sets no `dir`
(`mise.toml:268-270`), so a relative folder there is anchored to the repository root. An absolute
folder is written as typed, so a symlink to a drive keeps following its target when you repoint it.
The missing-folder note uses the written path, and the check that the mirror is not the CAS folder
compares where the paths lead. A folder an older install saved relative is anchored to the
directory you reinstall in.

`GE_BACKUP_HOUR` (0 to 23) moves the schedule and `GE_BACKUP_MIN_FREE_GB` the free-space floor;
both are written into the agent at install. A reinstall keeps the installed agent's folders,
hour, floor, database identity and CAS bucket unless you set them again. The installer checks
the hour and free-space floor before writing a replacement.

If installation stops, rerun `mise run db-dumps:install`. One installer runs at a time.
It keeps the accepted plist beside the proposal with a `.previous` suffix, or writes an
`.initial` marker for a first install. The installer commits the new settings when it removes
that file after `launchctl bootstrap` succeeds.
If the file remains, the next install unloads the proposal before checking new settings.
It reloads the previous agent or removes the proposal if this was the first install.
If launchd rejects a replacement, the installer restores the previous plist and tries to reload it.
In both cases it keeps `.previous` until the reload succeeds. A failed or interrupted reload can
leave the agent unloaded until the next attempt.

These commands remove the agent and its recovery files so it stays unloaded at the next login.

```sh
launchctl bootout gui/$(id -u)/com.general-environments.ge-backup
plist=~/Library/LaunchAgents/com.general-environments.ge-backup.plist
rm -f "$plist" "$plist.previous" "$plist.initial" "$plist.new" "$plist.previous.new"
rm -r ~/Library/Application\ Support/ge-backup
```

## When a night fails

A failed copy writes every `ERROR` line gcloud printed to `~/Library/Logs/ge-backup.log`, then the
last 20 lines of its output. gcloud prints each file's error mid-run, so the tail alone usually
shows only `Copying ...` lines. Its own log under `~/.config/gcloud/logs/` never has them,
because the worker processes that copy print errors to stderr only.

- **`ERROR: gs://<bucket>/jobs%2F<job>%2F... not found: 404.` beside a passing mirror:** a
  running job replaced that file after the listing. Nothing to do; a later night copies it.
- **`permission denied for schema ...` from `pg_dump`:** the migrator owns a schema that
  `grant_db_dump.sql` does not cover. Extend the grant to that schema and apply it as in
  Install step 1.
- **`gcloud crashed ... module 'ssl' has no attribute 'PROTOCOL_TLSv1'`:** gcloud is running on
  a Python built against OpenSSL 4. Homebrew's `python@3.14` has been one since 2026-10-26, and
  gcloud's bundled urllib3 needs that constant. Point gcloud's virtualenv at a Python built
  against OpenSSL 3, such as a uv-installed CPython:
  `gcloud config virtualenv create --force-create --enable-virtualenv --python-to-use=<python>`.

## Restore a dump

Restore into a new local `ge_test_*` database, never into Cloud SQL directly;
`restore.sh` refuses any other name, and any server but this machine's:

```sh
mise run db-dumps:restore ~/Backups/ge-db/current/ge.dump ge_test_restore
```

The restore and a dump with `GE_DB_DUMP_INSTANCE` set clear `PGHOSTADDR`, `PGSERVICE`,
`PGSERVICEFILE` and `PGPORT` so inherited settings cannot redirect the connection.
A direct dump without an instance keeps those settings. The restore server URI must use
`localhost`, `127.0.0.1` or `[::1]`. Put a nondefault port in `GE_DB_DUMP_RESTORE_SERVER`.
Each of its three `psql` calls passes `-X`, so a `~/.psqlrc` never runs against the restore.

It prints the restored database's Alembic head, which must equal `alembic_head` in
`~/Backups/ge-db/current/ge.json`. Putting a restored copy back into production is a cutover, done
with the [cutover runbook](cloud-sql-database-cutover.md)'s fences and verification.

For a non-superuser restore, `restore.sh` pins the dump archive via an open file descriptor (without
copying it) before listing it and leaves out extension entries and their comments when the local
server marks their default version as requiring superuser and untrusted. Trusted or non-superuser
extensions such as `pg_trgm` remain in the restore, including the indexes that use them.

A dump holds no publications and none of Zero's state, so restoring one into production takes
three more steps:

1. Stop Zero, and ask each contributor with a `developers` entry
   (`TF_VAR_developers`) to stop their local backend, before the restore. The
   restore's fence revokes only `PUBLIC` and the runtime login, so those logins can reconnect during it.
   The restore also drops their schema and table grants, so afterwards run `grant_developer.sql` as the
   migrator once per contributor, with `developer_user` set to that contributor's database user.
2. After the restore, rebuild `ge_zero_display` as the migrator. If the database still has it, run
   `uv run python services/api/scripts/migrate.py`: `restore_database_snapshot.sh` recreates only
   `public`, which leaves the publication empty, and the migrate step's converge adds its tables
   and the Zero login's grants back. In a new database, run Zero's first-time bootstrap
   (`uv run python infra/zero/bootstrap.py`, see `infra/zero/README.md`) instead. Bootstrap
   creates the publication and fails if one already exists.
3. Delete Zero's replica (`/data/replica.db` in its container) so that zero-cache copies the
   restored tables from scratch when it starts.

Before a worker starts on the restored database, do the vault check in
[worker-loop.md](worker-loop.md#start-and-inspect): the start deletes the secrets its rows do not name.

## Independent Cloud SQL exports (STA-359)

The nightly Mac copy and Cloud SQL's existing in-project backups/PITR stay as
they are. The independent export path is a separate operator-owned Terraform
root, `infra/cloud-sql-backups/`. It is not in the Deploy apply list and is
not yet provisioned or exercised. Dave creates or selects the independent
backup project through his own Terraform, enables its required APIs and
supplies an independently owned state bucket via backend configuration (not
a bucket in the database project). The root has no variable defaults.

For Dave's review, supply the source and backup project IDs, globally unique
backup bucket name, location, storage class, soft-delete period, dedicated
existing authorized export operator IAM member and independent backup-reader IAM member. The
root refuses a same-project destination. Its bucket prevents public access,
uses uniform bucket-level access, forbids forced destruction and has no
automatic object-deletion lifecycle or retention lock. The three SQL instance
service accounts are resolved from the source instances, deduplicated and
granted bucket-scoped object creation only. A plan fails while one of the three
instances doesn't exist. The root grants no source-project
IAM or export authority: Dave uses an existing trusted operator authorized
to export those databases. Treat direct Cloud SQL export authority as
database-read authority; the script's destination checks are not an IAM
restriction on that operator. A future automated principal needs separate
review of destination enforcement, not a new direct export grant here.
Terraform compares the reader with the export operator and every instance account without
regard to case. The export script also ignores case when comparing the two account emails
for submission and verification.
The independent reader gets bucket and object viewer access to that bucket
plus project-number lookup on the backup project. Service-account readers
must belong to the backup project; source-project service agents and other
external service accounts are refused. Before applying anything, Dave checks
inherited IAM and identity control too: a source-project administrator must
not be able to administer or delete the backup project or its state, and
an independent human reader must not be controlled by the source project.

The lane checks the proposal without contacting GCP:

```sh
terraform -chdir=infra/cloud-sql-backups init -backend=false -lockfile=readonly
terraform -chdir=infra/cloud-sql-backups fmt -check -recursive
terraform -chdir=infra/cloud-sql-backups validate
terraform -chdir=infra/cloud-sql-backups test
```

Only Dave plans and applies the reviewed configuration, after supplying all
variables and the independent GCS state backend. There are no live IAM
commands or cloud setup in the export script. After the bucket and grants
are independently verified, the operator submits one export pass:

```sh
infra/db-dumps/cloud-sql-export.sh submit \
  <source-project-id> <backup-project-id> <backup-bucket> \
  <export-account-email> <backup-reader-account-email>
```

Use separate, already-authenticated gcloud accounts in a configuration
without credential overrides or impersonation. The script passes explicit
project and account flags, checks the bucket's owning project number against
the selected backup project's number, and refuses an unverified or nonprivate
bucket. It submits nonparallel native SQL exports of `ge-dev-pg/ge`,
`ge-litellm-poc-pg/litellm` and `ge-refinement-pg/refinement` directly to the independent bucket, named by
instance/database and a UTC timestamp plus unique ID. There is no same-project
staging bucket, overwrite, deletion or new lock. Submission prints the
run ID and the three operation IDs and exits; it does not wait or report a
successful backup. A failed submission leaves the earlier operations
and any resulting objects in place. Record the IDs before leaving; if
interrupted, the operation may continue.

After the operator has confirmed completion (for example from a Cloud SQL
completion notification or the operation console), run the verification
checkpoint once, using the same destination and logged IDs:

```sh
infra/db-dumps/cloud-sql-export.sh verify \
  <source-project-id> <backup-project-id> <backup-bucket> \
  <export-account-email> <backup-reader-account-email> \
  <run-id> <ge-operation-id> <gateway-operation-id> <refinement-operation-id>
```

Verification describes each operation once and requires DONE with no
errors, the exact source instance/database, SQL export type and destination
URI. A pending, failed or mismatched operation fails the check; there is
no wait loop or retry timer. Only an operation that matches is followed
by a backup-reader check of its object's generation, nonzero size and
CRC32C metadata. These are not a downloaded-byte checksum or a restore proof.
Together the commands print object URIs, operation IDs, generations, lengths
and checksums, never database contents. Record those values in the recovery
logbook. An isolated import of each dump, schema/row checks and the gateway's
decryption checks from the [clone drill](cloud-sql-clone-drill.md) are required
before counting the new path as recoverable. Treat the dump contents as sensitive;
storage encryption at rest does not replace restricted IAM or independent key recovery.
The exports contain the three application databases, not other instance databases, roles, IAM users, credential
and key versions, or the continuous PITR logs.

Dave chooses the export cadence, retention/storage costs and workload
window after the first trial and isolated import. Native exports consume
instance resources; avoid backup overlap and check capacity before starting.
No nightly launch agent or production Mac dependency is added. A recurring
cloud execution, if approved, must be hosted independently of the Mac.
See [Cloud SQL export permissions](https://docs.cloud.google.com/sql/docs/postgres/import-export/import-export-sql#required_roles_and_permissions_for_exporting_from_cloud_sql_for_postgresql).

### `refinement`: try one export with a made-up person

Do this once, before the first person's data is in the database. Each person's schema is closed to
every other login, and Google's pages on exports and database users (read on 2026-12-24) don't say which
rights its export has. On a scratch Postgres a login with only `cloudsqlsuperuser` couldn't dump such a schema. An empty database proves nothing:
it has no such schema yet, so its export would pass and then fail from the first person on.

Open the way to the server and set `server` as in
[Close the database, once](../../infra/refinement/README.md#close-the-database-once). Then make the person:

```sh
owner=t2s_$(openssl rand -hex 16)
psql "$server dbname=refinement" -v ON_ERROR_STOP=1 -v owner="$owner" <<'SQL'
SET ROLE cloudsqlsuperuser; SET ROLE t2s_maker;
SELECT t2s_shared.make_owner(:'owner');
SET ROLE :"owner";
CREATE TABLE :"owner".export_test AS SELECT 1 AS n;
SQL
```

Submit one export pass and verify it, as above. The pass always exports all three databases, so this test
also copies the app's own database, `ge`, off-site. `verify` checks `ge` first, then `litellm`, and stops at
the first failure, so if it stops before `refinement`, read that operation itself with
`gcloud sql operations describe <refinement-operation-id> --project=<source-project-id>`. If `verify` fails
for `ge-refinement-pg/refinement`, this database has no off-site copy: read the operation's error and find
another way before anyone's data is in it. Remove the person in either case:

```sh
psql "$server dbname=refinement" -v ON_ERROR_STOP=1 -v owner="$owner" <<'SQL'
SET ROLE cloudsqlsuperuser; SET ROLE t2s_maker;
SELECT t2s_shared.drop_owner(:'owner');
SQL
```

### Restore an export of `refinement`

The file has schemas, tables, rows and grants, and no role. Each person's roles must be there first, and
`make_owner` makes them. The jobs' logins aren't needed: the service makes one for each new job. These
steps ran on a scratch Postgres 18 only, with a superuser's dump in place of Google's file. They use
`psql`, because the import has to go on after the errors named in step 3. `gcloud sql import` was not tried.

Restore into a new server, before the service uses it. Do all of
[Close the database, once](../../infra/refinement/README.md#close-the-database-once) there first, which also
sets `server`. Unpack the export to `refinement.sql`.

1. Make each person's roles, and lend yourself their rights for the import:

   ```sh
   owners=$(sed -nE 's/^CREATE SCHEMA (t2s_[0-9a-f]{32});$/\1/p' refinement.sql)
   for owner in $(echo "$owners"); do
     psql "$server dbname=refinement" -v ON_ERROR_STOP=1 -v owner="$owner" <<'SQL'
   SET ROLE cloudsqlsuperuser; SET ROLE t2s_maker;
   SELECT t2s_shared.make_owner(:'owner');
   GRANT :"owner" TO SESSION_USER WITH INHERIT TRUE;
   SQL
   done
   ```

2. Import the file:

   ```sh
   psql "$server dbname=refinement" -f refinement.sql > /dev/null 2> import.log
   ```

3. Look for other errors than the two expected ones. The schemas and `t2s_shared`'s functions exist already,
   and nobody but `t2s_maker` may change who can call those functions. This must print nothing:

   ```sh
   grep -E 'ERROR|FATAL' import.log | grep -vE 'already exists|permission denied for function'
   ```

4. Give the rights back:

   ```sh
   for owner in $(echo "$owners"); do
     psql "$server dbname=refinement" -v ON_ERROR_STOP=1 -v owner="$owner" <<'SQL'
   SET ROLE cloudsqlsuperuser; SET ROLE t2s_maker;
   REVOKE :"owner" FROM SESSION_USER;
   SQL
   done
   ```

5. Run `grant_refinement.sql` once more, as in the README. It compares every role and grant with the expected
   state and stops at any difference, also at a right that step 4 left.
6. Compare the number of rows in each table with the source, if it is still there.

`import.log` can quote rows. Protect both files like the export, and delete them afterwards.

## Cost

The database was 841 MB on 2026-10-04; a compressed custom-format dump was about 50 MB in
September. On 2026-10-27 the `public` schema was 5.1 GB and its dump 1.77 GB. Downloading it nightly is internet egress of cents a day. The first CAS copy is about
350 GiB of egress (roughly $40 at list price, once); later nights copy only new objects (list
prices, not checked against a bill).

## History

Until 2026-10-04 (#533) the plan was a Cloud Run job uploading to an ARCHIVE bucket
(`<project>-db-dumps`) that the Mac pulled from. It was never switched on (no image was ever
set), and the operator chose local-only backups instead: a second cloud copy in the same
project is not a backup. The bucket, its job, scheduler and alerts, and the `db-dump` image
were removed.

From 2026-11-02 the `jobs` mirror failed on most nights, with no error in the log. The night
printed only the copy's last 20 lines, and the next mirror overwrote the copy log. A hand rerun on
2026-11-06 caught the cause. A running job's VM replaced its `harbor.log.tail` between rsync's
listing and its download, so gcloud got a 404 for the listed version. A second hand pass hit the same 404 on
three other running jobs, so a retry would not have helped. The fix prints gcloud's `ERROR` lines
and lets a mirror pass when its only errors are these 404s.

From 2026-10-20 every database dump failed. zero-cache, switched on 2026-10-19 (#1086), creates
its schemas in `ge` under its own login, which the dump account cannot read, and `pg_dump` takes
every schema. The fix makes `dump.sh` leave out schemas another role owns, and publications.
