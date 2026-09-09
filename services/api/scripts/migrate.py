"""Upgrade the API database to Alembic head as the migrator identity.

The runtime identity in `.env` owns no DDL after the Cloud SQL cutover, so this
script prefers `GE_MIGRATE_DATABASE_URL`, then a running migrator proxy, then `.env`."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from urllib.parse import quote, urlencode

import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

MIGRATOR_URL_ENV = "GE_MIGRATE_DATABASE_URL"
PROXY_LINE = re.compile(
    r"cloud-sql-proxy\b.*?--unix-socket\s+(?P<root>\S+).*?"
    r"--impersonate-service-account\s+(?P<account>\S+?)\.gserviceaccount\.com\b.*?"
    r"(?P<instance>\S+:\S+:\S+)\s*$"
)


def migrator_url_from_processes(lines: Iterable[str], database: str) -> str | None:
    """The migrator proxy's socket URL, read from the live process list."""
    for line in lines:
        match = PROXY_LINE.search(line)
        if match and "migrator" in match["account"]:
            host = f"{match['root']}/{match['instance']}"
            user = quote(match["account"], safe="")
            return (
                f"postgresql+asyncpg://{user}@/{database}?{urlencode({'host': host})}"
            )
    return None


def choose_database_url(
    env: Mapping[str, str], process_lines: Iterable[str], default: str
) -> tuple[str, str]:
    """(url, source): explicit override, a running migrator proxy, then the default."""
    if env.get(MIGRATOR_URL_ENV):
        return env[MIGRATOR_URL_ENV], MIGRATOR_URL_ENV
    database = make_url(default).database or "ge"
    discovered = migrator_url_from_processes(process_lines, database)
    if discovered:
        return discovered, "running migrator proxy"
    return default, "GE_API_DATABASE_URL"


def refusal(user: str) -> str:
    return (
        f"{user} cannot create tables in schema public, so migrations cannot run "
        "as this identity. Start the migrator proxy (mise run control-plane:db:proxy "
        f"with the migrator identity) and rerun, or export {MIGRATOR_URL_ENV}."
    )


async def _schema_access(url: str) -> tuple[str, bool]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    sa.text(
                        "select current_user, "
                        "has_schema_privilege(current_user, 'public', 'CREATE')"
                    )
                )
            ).one()
            return str(row[0]), bool(row[1])
    finally:
        await engine.dispose()


def _process_lines() -> list[str]:
    result = subprocess.run(
        ["ps", "-axo", "command"], check=False, capture_output=True, text=True
    )
    return result.stdout.splitlines()


def main() -> int:
    from ge_api.settings import get_api_settings

    url, source = choose_database_url(
        os.environ, _process_lines(), get_api_settings().database_url
    )
    target = make_url(url)
    host = target.host or target.query.get("host")
    print(f"migrating {host}/{target.database} ({source})")
    user, allowed = asyncio.run(_schema_access(url))
    if not allowed:
        print(refusal(user), file=sys.stderr)
        return 2
    print(f"as {user}")
    env = {**os.environ, "GE_API_DATABASE_URL": url}
    for command in (["alembic", "upgrade", "head"], ["alembic", "current"]):
        completed = subprocess.run(command, env=env, check=False)
        if completed.returncode != 0:
            return completed.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
