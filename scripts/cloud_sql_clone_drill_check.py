#!/usr/bin/env python3
"""Check one Cloud SQL point-in-time drill clone; print counts and timestamps only.
Usage: cloud_sql_clone_drill_check.py gateway|app PROJECT ACCOUNT CLONE POINT_ISO"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import asyncpg
from google.cloud.sql.connector import create_async_connector
from google.oauth2.credentials import Credentials

#: A clone is <source instance>-drill-<mmdd> (okf/runbooks/cloud-sql-clone-drill.md).
CLONE_NAME = re.compile(r"(?P<source>.+)-drill-(?P<mmdd>[0-9]{4})")
USERS_API = (
    "https://sqladmin.googleapis.com/v1/projects/{project}/instances/{instance}/users"
)
MASTER_KEY_SECRET = "ge-litellm-poc-master-key"


@dataclass(frozen=True)
class Kind:
    """One drill check: its live source instance and the clone login and database."""

    source: str
    user: str
    database: str
    #: The login already exists on the instance, so only its password is set.
    user_exists: bool


KINDS = {
    "gateway": Kind("ge-litellm-poc-pg", "litellm", "litellm", user_exists=True),
    "app": Kind("ge-dev-pg", "drill_reader", "ge", user_exists=False),
}


class Reconnect(Exception):
    """Raised by app() after granting pg_read_all_data, so main() reconnects once."""


def gcloud(*args: str) -> str:
    """Run gcloud and return stdout, which the caller never prints."""
    done = subprocess.run(["gcloud", *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def sql_admin(method: str, url: str, token: str, body: dict[str, str]) -> str:
    """Send one SQL Admin users call and return its operation name."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req) as resp:
        return str(json.load(resp)["name"])


def utc(value: datetime | None) -> datetime | None:
    """Prisma writes UTC timestamps without a zone; read them as UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def newest_report(newest: datetime | None, point: datetime) -> dict[str, Any]:
    """The newest restored row against the restore point, in seconds."""
    if newest is None:
        return {"newest_row": None}
    return {
        "newest_row": newest.isoformat(),
        "seconds_before_point": round((point - newest).total_seconds(), 1),
    }


def is_month_day(mmdd: str) -> bool:
    """Whether *mmdd* is a real month and day; 2024 is a leap year, so 0229 counts."""
    try:
        datetime.strptime(f"2024{mmdd}", "%Y%m%d")
    except ValueError:
        return False
    return True


def refusal(kind: str, clone: str, point: datetime) -> str | None:
    """Why the check must not run against *clone*, or None when it may."""
    match = CLONE_NAME.fullmatch(clone)
    if (
        kind not in KINDS
        or match is None
        or match["source"] != KINDS[kind].source
        or not is_month_day(match["mmdd"])
    ):
        return f"refusing: {clone} is not a {kind} -drill-<mmdd> clone"
    if point.tzinfo is None:
        return "refusing: the restore point has no zone; end it in Z"
    return None


def decrypt_counts(values: list[Any], master: str) -> tuple[int, int]:
    """Count the strings in *values* and how many of them decrypt under *master*."""
    from litellm.proxy.common_utils.encrypt_decrypt_utils import (
        decrypt_if_encrypted_with,
    )

    strings = [value for value in values if isinstance(value, str)]
    return len(strings), sum(
        decrypt_if_encrypted_with(value, master) is not None for value in strings
    )


async def gateway(conn: Any, out: dict[str, Any], master: str) -> None:
    """Counts and decryption results for the gateway's LiteLLM tables."""
    out["prisma_migrations"] = await conn.fetchval(
        'SELECT count(*) FROM "_prisma_migrations"'
    )
    creds = await conn.fetch(
        "SELECT credential_name, credential_values::text AS v "
        'FROM "LiteLLM_CredentialsTable"'
    )
    stats = {
        "rows": len(creds),
        "saved_key_rows": 0,
        "values": 0,
        "decrypted": 0,
        "saved_key_values": 0,
        "saved_key_decrypted": 0,
    }
    for row in creds:
        values, decrypted = decrypt_counts(
            list((json.loads(row["v"]) or {}).values()), master
        )
        stats["values"] += values
        stats["decrypted"] += decrypted
        if row["credential_name"].startswith("ge-sk-cred-"):
            stats["saved_key_rows"] += 1
            stats["saved_key_values"] += values
            stats["saved_key_decrypted"] += decrypted
    out["credentials"] = stats
    models = await conn.fetch(
        'SELECT litellm_params::text AS p FROM "LiteLLM_ProxyModelTable"'
    )
    mstats = {"rows": len(models), "values": 0, "decrypted": 0}
    for row in models:
        values, decrypted = decrypt_counts(
            list((json.loads(row["p"]) or {}).values()), master
        )
        mstats["values"] += values
        mstats["decrypted"] += decrypted
    out["models"] = mstats
    out["verification_tokens"] = await conn.fetchval(
        'SELECT count(*) FROM "LiteLLM_VerificationToken"'
    )
    times = [
        await conn.fetchval('SELECT max("startTime") FROM "LiteLLM_SpendLogs"'),
        await conn.fetchval('SELECT max(updated_at) FROM "LiteLLM_CredentialsTable"'),
        await conn.fetchval('SELECT max(updated_at) FROM "LiteLLM_VerificationToken"'),
    ]
    stamps = [stamp for t in times if (stamp := utc(t)) is not None]
    out["_newest"] = max(stamps, default=None)


async def app(conn: Any, out: dict[str, Any]) -> None:
    """Schema head, databases, table sizes and newest created_at on the app clone."""
    out["database"] = await conn.fetchval("SELECT current_database()")
    out["search_path"] = await conn.fetchval("SELECT current_setting('search_path')")
    #: The app's Alembic env sets no version_table_schema, so its head lives in public.
    schema = "public"
    out["schema_usage"] = await conn.fetchval(
        "SELECT has_schema_privilege($1, 'USAGE')", schema
    )
    granted = False
    try:
        rows = await conn.fetch(
            f'SELECT version_num FROM "{schema}".alembic_version ORDER BY 1'
        )
        revisions = sorted(str(row[0]) for row in rows if row[0])
        out["alembic_version"] = ",".join(revisions) if revisions else None
    except asyncpg.UndefinedTableError:
        out["read_grant"] = "not tried: public has no alembic_version"
    except asyncpg.InsufficientPrivilegeError:
        # Review, shown invalid: the login joins cloudsqlsuperuser; the 2026-12-03 drill
        # ran this grant on its clone, then read the Alembic head (clone-drill runbook).
        # A refused grant is kept in read_grant, and failure() fails the run when the
        # Alembic head is missing or empty.
        try:
            await conn.execute("GRANT pg_read_all_data TO CURRENT_USER")
            granted = True
            out["read_grant"] = "pg_read_all_data granted on the clone"
        except asyncpg.PostgresError as exc:
            out["read_grant"] = f"refused: {type(exc).__name__}"
    if granted:
        raise Reconnect
    out["databases"] = [
        r[0]
        for r in await conn.fetch(
            "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY 1"
        )
    ]
    out["schema_tables"] = await conn.fetchval(
        "SELECT count(*) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = $1 AND c.relkind IN ('r', 'p')",
        schema,
    )
    out["table_row_estimates"] = {
        r[0]: r[1]
        for r in await conn.fetch(
            "SELECT c.relname, c.reltuples::bigint FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = $1 AND c.relkind = 'r' ORDER BY c.reltuples DESC",
            schema,
        )
    }
    if "alembic_version" not in out:
        return
    tables = [
        r[0]
        for r in await conn.fetch(
            "SELECT c.relname FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = $1 AND c.relkind = 'r' "
            "AND a.attname = 'created_at' AND NOT a.attisdropped ORDER BY 1",
            schema,
        )
    ]
    newest: datetime | None = None
    for table in tables:
        value = utc(
            await conn.fetchval(f'SELECT max(created_at) FROM "{schema}"."{table}"')
        )
        if value is not None and (newest is None or value > newest):
            newest = value
    out["created_at_tables"] = len(tables)
    out["_newest"] = newest


def set_clone_password(
    kind: Kind, project: str, clone: str, token: str, password: str
) -> str:
    """Give the kind's login a fresh password on the clone; returns the operation."""
    url = USERS_API.format(project=project, instance=clone)
    body = {"name": kind.user, "password": password}
    if not kind.user_exists:
        try:
            return sql_admin("POST", url, token, body)
        except urllib.error.HTTPError as exc:
            if exc.code != 409:
                raise
    return sql_admin("PUT", f"{url}?name={kind.user}", token, body)


def failure(kind: str, out: dict[str, Any]) -> str | None:
    """Why a finished run failed its data probes, or None when they passed."""
    # Review, shown invalid: created_at records transaction start, and the
    # restore point is echoed only for seconds_before_point diagnostics. Failing
    # on negative delta or adding a provenance gate is barred by Code rule 14.
    if kind == "app" and "alembic_version" not in out:
        return "alembic_version unreadable: the app check did not finish"
    if kind == "app" and not out["alembic_version"]:
        return "alembic_version is empty: the clone names no revision"
    if kind == "gateway":
        tables = ("credentials", "models")
        checked = sum(out[t]["values"] for t in tables)
        missed = checked - sum(out[t]["decrypted"] for t in tables)
        if not checked:
            return "no stored values to decrypt: the gateway check proved nothing"
        if missed:
            return f"{missed} stored values did not decrypt under the master key"
    return None


async def main(argv: list[str]) -> None:
    """Set a throwaway login on the clone, run the checks, print counts and timings."""
    kind, project, account, clone, point_iso = argv[:5]
    point = datetime.fromisoformat(point_iso.replace("Z", "+00:00"))
    if reason := refusal(kind, clone, point):
        sys.exit(reason)
    spec = KINDS[kind]
    started = time.monotonic()
    token = gcloud("auth", "print-access-token", f"--account={account}")
    scope = (f"--project={project}", f"--account={account}")
    # Review, shown invalid: refusal() already blocks source instances and bad
    # dates, and runbook clones carry no extra labels. Adding a pre-write label
    # or clone-provenance refusal before password rotation is barred by Code rule 14.
    connection_name = gcloud(
        "sql", "instances", "describe", clone, *scope, "--format=value(connectionName)"
    )
    password = secrets.token_urlsafe(24)
    op = set_clone_password(spec, project, clone, token, password)
    gcloud("sql", "operations", "wait", op, *scope, "--timeout=unlimited")
    out: dict[str, Any] = {
        "kind": kind,
        "clone": clone,
        "restore_point": point_iso,
        "login": f"{spec.user} (clone-only password)",
    }
    master = ""
    if kind == "gateway":
        secret = f"--secret={MASTER_KEY_SECRET}"
        master = gcloud("secrets", "versions", "access", "latest", secret, *scope)
    connector = await create_async_connector(
        credentials=Credentials(token=token), refresh_strategy="lazy"
    )
    try:
        # Review (#3397), shown invalid: two is not a cap (Code rule 12). The first
        # connection reads alembic_version or grants pg_read_all_data and raises
        # Reconnect; only the second has the grant, and a third would repeat it.
        for _attempt in range(2):
            conn = await connector.connect_async(
                connection_name,
                "asyncpg",
                user=spec.user,
                password=password,
                db=spec.database,
            )
            out.setdefault("first_query_at_s", round(time.monotonic() - started, 1))
            try:
                await (
                    gateway(conn, out, master) if kind == "gateway" else app(conn, out)
                )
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
    if reason := failure(kind, out):
        sys.exit(reason)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
