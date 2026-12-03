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

The [check program](#6-the-check-program) makes both logins through the SQL Admin API
on the clone, with a password it generates and never prints:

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
which returns nothing for a wrong key or a plaintext value. Run it with
`uv run --with pynacl==1.6.2` (the gateway lock's version), because the legacy cipher
needs `nacl`. The check also counts `_prisma_migrations`, the `ge-sk-cred-*` saved-key
rows and `LiteLLM_VerificationToken`. It compares the newest of
`LiteLLM_SpendLogs."startTime"` and the credentials and verification-token tables'
`updated_at` against the restore point.

**App.** The check prints `alembic_version` and the database list. The operator compares
the version with `uv run alembic heads` on main, which matches only when no migration
merged after the restore point, and checks that the databases `ge`, `temporal`,
`temporal_visibility` and `alert_triage` exist. The check counts
the tables in `public` and lists the ten largest by `pg_class.reltuples`, because the
statistics views read zero on a fresh clone. It finds the newest `max(created_at)` over every
table that has the column, with a 30 s statement timeout per table. A table without a
timestamp, such as `session_revocations` (only `provider` and `session_id`), cannot show
whether rows written after the point are missing, so the newest-row result covers only the
tables it read.

## 5. Delete

Check the name before each write. Delete only a name that ends in `-drill-<mmdd>`.

```sh
gcloud sql instances patch <inst>-drill-<mmdd> --no-deletion-protection --project=$P --account=$A --quiet
gcloud sql instances delete <inst>-drill-<mmdd> --project=$P --account=$A --quiet
gcloud sql instances list --project=$P --account=$A --filter="name~drill" --format="value(name)"   # prints nothing
```

## 6. The check program

Save the program below as `drill_check.py` outside the repository, set `CHECK` to that
file's absolute path, and run it from the repository root, whose environment has the
Cloud SQL connector, `asyncpg` and LiteLLM 1.109.0. It refuses any clone whose name does
not end in `-drill-<mmdd>`, and prints one JSON object of counts and timestamps. When the
app check cannot read `alembic_version`, because the read grant was refused or a reconnect
did not help, the program prints what it did read and exits non-zero.

```sh
CHECK=/absolute/path/outside/the/repo/drill_check.py
uv run --with pynacl==1.6.2 python -I "$CHECK" gateway $P $A ge-litellm-poc-pg-drill-<mmdd> "$T"
uv run --with pynacl==1.6.2 python -I "$CHECK" app $P $A ge-dev-pg-drill-<mmdd> "$T"
```

```python
"""Cloud SQL clone drill check: logs in to one -drill-<mmdd> clone and prints counts only.
Usage: drill_check.py gateway|app PROJECT ACCOUNT CLONE RESTORE_POINT_ISO"""

import asyncio
import json
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime

from google.cloud.sql.connector import create_async_connector
from google.oauth2.credentials import Credentials

CLONE_NAME = re.compile(r"-drill-\d{4}$")
API = "https://sqladmin.googleapis.com/v1/projects/{p}/instances/{i}/users"


class Reconnect(Exception):
    """Raised by app() after granting pg_read_all_data, so main() reconnects once."""


def gcloud(*args: str) -> str:
    """Run gcloud and return stdout, which the caller never prints."""
    done = subprocess.run(["gcloud", *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def sql_admin(method: str, url: str, token: str, body: dict) -> str:
    """Send one SQL Admin users call and return its operation name."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req) as resp:
        return json.load(resp)["name"]


def utc(value: datetime | None) -> datetime | None:
    """Prisma writes UTC timestamps without a zone; read them as UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def newest_report(newest: datetime | None, point: datetime) -> dict:
    """The newest restored row against the restore point, in seconds."""
    if newest is None:
        return {"newest_row": None}
    return {"newest_row": newest.isoformat(), "seconds_before_point": round((point - newest).total_seconds(), 1)}


async def gateway(conn, out: dict, master: str) -> None:
    """Counts and decryption results for the gateway's LiteLLM tables."""
    from litellm.proxy.common_utils.encrypt_decrypt_utils import decrypt_if_encrypted_with

    out["prisma_migrations"] = await conn.fetchval('SELECT count(*) FROM "_prisma_migrations"')
    creds = await conn.fetch('SELECT credential_name, credential_values::text AS v, updated_at FROM "LiteLLM_CredentialsTable"')
    stats = {"rows": len(creds), "saved_key_rows": 0, "values": 0, "decrypted": 0, "saved_key_values": 0, "saved_key_decrypted": 0}
    for row in creds:
        saved = row["credential_name"].startswith("ge-sk-cred-")
        stats["saved_key_rows"] += saved
        for value in (json.loads(row["v"]) or {}).values():
            if not isinstance(value, str):
                continue
            ok = decrypt_if_encrypted_with(value, master) is not None
            stats["values"] += 1
            stats["decrypted"] += ok
            stats["saved_key_values"] += saved
            stats["saved_key_decrypted"] += saved and ok
    out["credentials"] = stats
    models = await conn.fetch('SELECT litellm_params::text AS p FROM "LiteLLM_ProxyModelTable"')
    mstats = {"rows": len(models), "values": 0, "decrypted": 0}
    for row in models:
        for value in (json.loads(row["p"]) or {}).values():
            if isinstance(value, str):
                mstats["values"] += 1
                mstats["decrypted"] += decrypt_if_encrypted_with(value, master) is not None
    out["models"] = mstats
    out["verification_tokens"] = await conn.fetchval('SELECT count(*) FROM "LiteLLM_VerificationToken"')
    times = [
        await conn.fetchval('SELECT max("startTime") FROM "LiteLLM_SpendLogs"'),
        await conn.fetchval('SELECT max(updated_at) FROM "LiteLLM_CredentialsTable"'),
        await conn.fetchval('SELECT max(updated_at) FROM "LiteLLM_VerificationToken"'),
    ]
    out["_newest"] = max((utc(t) for t in times if t is not None), default=None)


async def app(conn, out: dict) -> None:
    """Schema head, databases, largest tables and the newest row on the app clone."""
    import asyncpg

    out["database"] = await conn.fetchval("SELECT current_database()")
    out["search_path"] = await conn.fetchval("SELECT current_setting('search_path')")
    found = await conn.fetch(
        "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relname = 'alembic_version'"
    )
    out["alembic_schema"] = [r[0] for r in found]
    schema = out["alembic_schema"][0] if found else "public"
    out["schema_usage"] = await conn.fetchval("SELECT has_schema_privilege($1, 'USAGE')", schema)
    try:
        out["alembic_version"] = await conn.fetchval(f'SELECT version_num FROM "{schema}".alembic_version')
    except (asyncpg.InsufficientPrivilegeError, asyncpg.UndefinedTableError):
        try:
            await conn.execute("GRANT pg_read_all_data TO CURRENT_USER")
            out["read_grant"] = "pg_read_all_data granted on the clone"
        except asyncpg.PostgresError as exc:
            out["read_grant"] = f"refused: {type(exc).__name__}"
    if "alembic_version" not in out and out.get("read_grant", "").startswith("pg_read"):
        await conn.close()
        raise Reconnect
    out["databases"] = [r[0] for r in await conn.fetch("SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY 1")]
    out["schema_tables"] = await conn.fetchval(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = $1 AND c.relkind IN ('r', 'p')",
        schema,
    )
    out["largest_tables"] = {
        r[0]: r[1]
        for r in await conn.fetch(
            "SELECT c.relname, c.reltuples::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = $1 AND c.relkind = 'r' ORDER BY c.reltuples DESC LIMIT 10",
            schema,
        )
    }
    if "alembic_version" not in out:
        return
    tables = [
        r[0]
        for r in await conn.fetch(
            "SELECT c.relname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = $1 AND c.relkind = 'r' "
            "AND a.attname = 'created_at' AND NOT a.attisdropped ORDER BY 1",
            schema,
        )
    ]
    await conn.execute("SET statement_timeout = '30s'")
    newest, scanned, timed_out = None, 0, []
    for table in tables:
        try:
            value = utc(await conn.fetchval(f'SELECT max(created_at) FROM "{schema}"."{table}"'))
        except asyncpg.QueryCanceledError:
            timed_out.append(table)
            continue
        scanned += 1
        if value is not None and (newest is None or value > newest):
            newest = value
    out["created_at_tables"] = {"scanned": scanned, "timed_out": timed_out}
    out["_newest"] = newest


async def main() -> None:
    """Set a throwaway login on the clone, run the checks, print counts and timings."""
    kind, project, account, clone, point_iso = sys.argv[1:6]
    if not CLONE_NAME.search(clone) or kind not in ("gateway", "app"):
        sys.exit(f"refusing: {clone} is not a -drill-<mmdd> clone")
    point = datetime.fromisoformat(point_iso.replace("Z", "+00:00"))
    started = time.monotonic()
    token = gcloud("auth", "print-access-token", f"--account={account}")
    password = secrets.token_urlsafe(24)
    url = API.format(p=project, i=clone)
    if kind == "gateway":
        user, db = "litellm", "litellm"
        op = sql_admin("PUT", f"{url}?name={user}", token, {"name": user, "password": password})
    else:
        user, db = "drill_reader", "ge"
        try:
            op = sql_admin("POST", url, token, {"name": user, "password": password})
        except urllib.error.HTTPError as exc:
            if exc.code != 409:
                raise
            op = sql_admin("PUT", f"{url}?name={user}", token, {"name": user, "password": password})
    gcloud("sql", "operations", "wait", op, f"--project={project}", f"--account={account}", "--timeout=600")
    out: dict = {"kind": kind, "clone": clone, "restore_point": point_iso, "login": f"{user} (clone-only password)"}
    master = ""
    if kind == "gateway":
        master = gcloud("secrets", "versions", "access", "latest", "--secret=ge-litellm-poc-master-key", f"--project={project}", f"--account={account}")
    connector = await create_async_connector(credentials=Credentials(token=token), refresh_strategy="lazy")
    icn = f"{project}:us-east1:{clone}"
    try:
        for _attempt in range(2):
            conn = await connector.connect_async(icn, "asyncpg", user=user, password=password, db=db)
            out["first_query_at_s"] = round(time.monotonic() - started, 1)
            try:
                await (gateway(conn, out, master) if kind == "gateway" else app(conn, out))
                break
            except Reconnect:
                continue
            finally:
                if not conn.is_closed():
                    await conn.close()
    finally:
        master = ""
        await connector.close_async()
    out.update(newest_report(out.pop("_newest", None), point))
    out["checks_seconds"] = round(time.monotonic() - started, 1)
    print(json.dumps(out, indent=1, default=str))
    if kind == "app" and "alembic_version" not in out:
        sys.exit("alembic_version unreadable: the app check did not finish")


asyncio.run(main())
```

Two things changed after the 2026-12-03 run, and the checks themselves did not. The
clone-name check was fixed to `-drill-1203` and now accepts any `-drill-<mmdd>`. An
unreadable `alembic_version`, after a refused read grant or a second failed reconnect,
used to print partial JSON with exit code 0; the program now exits non-zero after it.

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
  were read within the timeout. Tables without a timestamp, `session_revocations` among
  them, were not checked for rows lost after the point.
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
