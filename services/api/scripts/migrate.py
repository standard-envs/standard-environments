"""Upgrade the API database to Alembic head as the migrator identity, not the runtime.

Order: GE_MIGRATE_DATABASE_URL, control-plane proxy identity, ps discovery, .env."""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import quote, urlencode

import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

MIGRATOR_URL_ENV = "GE_MIGRATE_DATABASE_URL"
CONTROL_PLANE_DEV = (
    Path(__file__).resolve().parents[3] / "infra" / "control-plane" / "dev"
)
TARGET_FILE = ".terraform/ge-cloud-sql-target.env"
PROXY_IDENTITY_FILE = ".terraform/ge-cloud-sql-proxy.identity"
PROXY_LINE = re.compile(
    r"cloud-sql-proxy\b.*?--unix-socket\s+(?P<root>\S+).*?"
    r"--impersonate-service-account\s+(?P<account>\S+?)\.gserviceaccount\.com\b.*?"
    r"(?P<instance>\S+:\S+:\S+)\s*$"
)


def socket_url(user: str, socket_dir: str, database: str) -> str:
    query = urlencode({"host": socket_dir})
    return f"postgresql+asyncpg://{quote(user, safe='')}@/{database}?{query}"


def instance_of(url: str) -> str | None:
    """The Cloud SQL instance a socket URL points at (last path segment of `host`)."""
    host = make_url(url).query.get("host")
    return host.rsplit("/", 1)[-1] if isinstance(host, str) and ":" in host else None


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=value lines written with bash `%q` quoting (prepare/proxy tasks)."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        key, sep, raw = line.partition("=")
        if sep and key.strip():
            parts = shlex.split(raw)
            values[key.strip()] = parts[0] if parts else ""
    return values


def migrator_url_from_control_plane(dev_dir: Path, database: str) -> str | None:
    """The proxy `mise run control-plane:db:proxy` started, if its socket is live."""
    target = read_env_file(dev_dir / TARGET_FILE)
    identity = read_env_file(dev_dir / PROXY_IDENTITY_FILE)
    instance = identity.get("GE_CLOUD_SQL_PROXY_INSTANCE")
    root = identity.get("GE_CLOUD_SQL_PROXY_SOCKET_ROOT")
    user = target.get("GE_DB_MIGRATOR_USER")
    if not (instance and root and user):
        return None
    if instance != target.get("GE_CLOUD_SQL_INSTANCE_CONNECTION_NAME"):
        return None
    if not (Path(root) / instance / ".s.PGSQL.5432").exists():
        return None
    return socket_url(user, f"{root}/{instance}", database)


def migrator_url_from_processes(
    lines: Iterable[str], database: str, instance: str | None
) -> str | None:
    """An impersonating migrator proxy from the process list, pinned to `instance`."""
    for line in lines:
        match = PROXY_LINE.search(line)
        if not match or "migrator" not in match["account"]:
            continue
        if instance is not None and match["instance"] != instance:
            continue
        return socket_url(
            match["account"], f"{match['root']}/{match['instance']}", database
        )
    return None


def choose_database_url(
    env: Mapping[str, str],
    process_lines: Iterable[str],
    default: str,
    dev_dir: Path = CONTROL_PLANE_DEV,
) -> tuple[str, str]:
    """(url, source) in the module docstring's order."""
    if env.get(MIGRATOR_URL_ENV):
        return env[MIGRATOR_URL_ENV], MIGRATOR_URL_ENV
    database = make_url(default).database or "ge"
    from_files = migrator_url_from_control_plane(dev_dir, database)
    if from_files:
        return from_files, "control-plane proxy identity"
    from_ps = migrator_url_from_processes(process_lines, database, instance_of(default))
    if from_ps:
        return from_ps, "running migrator proxy"
    return default, "GE_API_DATABASE_URL"


def preflight_url(url: str) -> str:
    """The preflight always speaks asyncpg; Alembic accepts either driver name."""
    return (
        make_url(url)
        .set(drivername="postgresql+asyncpg")
        .render_as_string(hide_password=False)
    )


def refusal(user: str) -> str:
    return (
        f"{user} cannot create tables in schema public, so migrations cannot run "
        "as this identity. Start the migrator proxy (mise run control-plane:db:proxy) "
        f"and rerun, or export {MIGRATOR_URL_ENV}."
    )


async def _schema_access(url: str) -> tuple[str, bool]:
    engine = create_async_engine(preflight_url(url))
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
