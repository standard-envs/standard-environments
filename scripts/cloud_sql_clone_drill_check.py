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
from datetime import UTC, datetime
from typing import Any

import asyncpg
from google.cloud.sql.connector import create_async_connector
from google.oauth2.credentials import Credentials

#: The only instances this check logs in to (okf/runbooks/cloud-sql-clone-drill.md).
CLONE_NAME = re.compile(r"-drill-\d{4}$")
USERS_API = (
    "https://sqladmin.googleapis.com/v1/projects/{project}/instances/{instance}/users"
)
REGION = "us-east1"
MASTER_KEY_SECRET = "ge-litellm-poc-master-key"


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
        saved = row["credential_name"].startswith("ge-sk-cred-")
        values, decrypted = decrypt_counts(
            list((json.loads(row["v"]) or {}).values()), master
        )
        stats["values"] += values
        stats["decrypted"] += decrypted
        if saved:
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
    """Schema head, databases, largest tables and newest created_at on the app clone."""
    out["database"] = await conn.fetchval("SELECT current_database()")
    out["search_path"] = await conn.fetchval("SELECT current_setting('search_path')")
    found = await conn.fetch(
        "SELECT n.nspname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relname = 'alembic_version'"
    )
    out["alembic_schema"] = [r[0] for r in found]
    schema = out["alembic_schema"][0] if found else "public"
    out["schema_usage"] = await conn.fetchval(
        "SELECT has_schema_privilege($1, 'USAGE')", schema
    )
    try:
        out["alembic_version"] = await conn.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        )
    except (asyncpg.InsufficientPrivilegeError, asyncpg.UndefinedTableError):
        try:
            await conn.execute("GRANT pg_read_all_data TO CURRENT_USER")
            out["read_grant"] = "pg_read_all_data granted on the clone"
        except asyncpg.PostgresError as exc:
            out["read_grant"] = f"refused: {type(exc).__name__}"
    if "alembic_version" not in out and out.get("read_grant", "").startswith("pg_read"):
        raise Reconnect
    out["databases"] = [
        r[0]
        for r in await conn.fetch(
            "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY 1"
        )
    ]
    out["schema_tables"] = await conn.fetchval(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = $1 AND c.relkind IN ('r', 'p')",
        schema,
    )
    out["largest_tables"] = {
        r[0]: r[1]
        for r in await conn.fetch(
            "SELECT c.relname, c.reltuples::bigint FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = $1 AND c.relkind = 'r' "
            "ORDER BY c.reltuples DESC LIMIT 10",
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
    kind: str, project: str, clone: str, token: str, password: str
) -> tuple[str, str, str]:
    """Give the check's login a fresh password on the clone.
    Returns (user, database, SQL Admin operation)."""
    url = USERS_API.format(project=project, instance=clone)
    body = {"password": password}
    if kind == "gateway":
        return (
            "litellm",
            "litellm",
            sql_admin("PUT", f"{url}?name=litellm", token, {"name": "litellm", **body}),
        )
    try:
        return (
            "drill_reader",
            "ge",
            sql_admin("POST", url, token, {"name": "drill_reader", **body}),
        )
    except urllib.error.HTTPError as exc:
        if exc.code != 409:
            raise
    return (
        "drill_reader",
        "ge",
        sql_admin(
            "PUT", f"{url}?name=drill_reader", token, {"name": "drill_reader", **body}
        ),
    )


async def main(argv: list[str]) -> None:
    """Set a throwaway login on the clone, run the checks, print counts and timings."""
    kind, project, account, clone, point_iso = argv[:5]
    if not CLONE_NAME.search(clone) or kind not in ("gateway", "app"):
        sys.exit(f"refusing: {clone} is not a -drill-<mmdd> clone")
    point = datetime.fromisoformat(point_iso.replace("Z", "+00:00"))
    started = time.monotonic()
    token = gcloud("auth", "print-access-token", f"--account={account}")
    password = secrets.token_urlsafe(24)
    user, db, op = set_clone_password(kind, project, clone, token, password)
    gcloud(
        "sql",
        "operations",
        "wait",
        op,
        f"--project={project}",
        f"--account={account}",
        "--timeout=unlimited",
    )
    out: dict[str, Any] = {
        "kind": kind,
        "clone": clone,
        "restore_point": point_iso,
        "login": f"{user} (clone-only password)",
    }
    master = ""
    if kind == "gateway":
        master = gcloud(
            "secrets",
            "versions",
            "access",
            "latest",
            f"--secret={MASTER_KEY_SECRET}",
            f"--project={project}",
            f"--account={account}",
        )
    connector = await create_async_connector(
        credentials=Credentials(token=token), refresh_strategy="lazy"
    )
    try:
        for _attempt in range(2):
            conn = await connector.connect_async(
                f"{project}:{REGION}:{clone}",
                "asyncpg",
                user=user,
                password=password,
                db=db,
            )
            out["first_query_at_s"] = round(time.monotonic() - started, 1)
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
    if kind == "app" and "alembic_version" not in out:
        sys.exit("alembic_version unreadable: the app check did not finish")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
