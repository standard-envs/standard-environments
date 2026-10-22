"""Upgrade the API database to Alembic head as the migrator identity, not the runtime.

Order: GE_MIGRATE_DATABASE_URL, control-plane proxy identity, ps discovery, .env."""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import stat
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import quote, urlencode

import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

MIGRATOR_URL_ENV = "GE_MIGRATE_DATABASE_URL"
#: The source naming the app's runtime URL, the only one read as in-process Cloud SQL.
RUNTIME_SOURCE = "GE_API_DATABASE_URL"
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
    """The Cloud SQL instance a socket URL points at (last segment of `host`)."""
    host = make_url(url).query.get("host")
    return host.rsplit("/", 1)[-1] if isinstance(host, str) and ":" in host else None


def in_process_instance(url: str, configured: str | None = None) -> str | None:
    """The Cloud SQL instance a host-less URL reaches in-process, from
    `GE_API_CLOUD_SQL_INSTANCE` unless given; None for a URL naming a host or socket."""
    parsed = make_url(url)
    if parsed.host or parsed.query.get("host"):
        return None
    if configured is None:
        from ge_api.settings import get_api_settings

        configured = get_api_settings().cloud_sql_instance
    return configured or None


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


def migrator_url_from_control_plane(
    dev_dir: Path, database: str, instance: str
) -> str | None:
    """The control-plane task's proxy, if its socket is live for `instance`."""
    target = read_env_file(dev_dir / TARGET_FILE)
    identity = read_env_file(dev_dir / PROXY_IDENTITY_FILE)
    root = identity.get("GE_CLOUD_SQL_PROXY_SOCKET_ROOT")
    user = target.get("GE_DB_MIGRATOR_USER")
    if not (root and user):
        return None
    if instance != identity.get("GE_CLOUD_SQL_PROXY_INSTANCE"):
        return None
    if instance != target.get("GE_CLOUD_SQL_INSTANCE_CONNECTION_NAME"):
        return None
    if not proxy_is_live(identity.get("GE_CLOUD_SQL_PROXY_PID"), Path(root) / instance):
        return None
    return socket_url(user, f"{root}/{instance}", database)


def proxy_is_live(pid: str | None, socket_dir: Path) -> bool:
    """The recorded PID still runs and the socket path is a real Unix socket."""
    try:
        os.kill(int(pid or ""), 0)
    except (ValueError, ProcessLookupError, PermissionError):
        return False
    path = socket_dir / ".s.PGSQL.5432"
    return path.exists() and stat.S_ISSOCK(path.stat().st_mode)


def migrator_url_from_processes(
    lines: Iterable[str], database: str, instance: str
) -> str | None:
    """An impersonating migrator proxy from the process list, pinned to `instance`."""
    for line in lines:
        match = PROXY_LINE.search(line)
        if not match or "migrator" not in match["account"]:
            continue
        if match["instance"] != instance:
            continue
        return socket_url(
            match["account"], f"{match['root']}/{match['instance']}", database
        )
    return None


def starting_database_url(env: Mapping[str, str]) -> str:
    """The app's URL, where discovery starts; required unless the migrator's own
    is set, because there is no default database to fall back to."""
    from ge_api.settings import get_api_settings

    settings = get_api_settings()
    if env.get(MIGRATOR_URL_ENV):
        return settings.database_url
    return settings.required_database_url()


def choose_database_url(
    env: Mapping[str, str],
    process_lines: Iterable[str],
    default: str,
    dev_dir: Path = CONTROL_PLANE_DEV,
    cloud_sql_instance: str | None = None,
) -> tuple[str, str]:
    """(url, source) in the module docstring's order; discovery only for Cloud SQL,
    named by the socket URL or, for a host-less URL, `in_process_instance`."""
    if env.get(MIGRATOR_URL_ENV):
        return env[MIGRATOR_URL_ENV], MIGRATOR_URL_ENV
    instance = instance_of(default) or in_process_instance(default, cloud_sql_instance)
    if instance is None:  # localhost or another plain host: never redirected
        return default, RUNTIME_SOURCE
    database = make_url(default).database or "ge"
    from_files = migrator_url_from_control_plane(dev_dir, database, instance)
    if from_files:
        return from_files, "control-plane proxy identity"
    from_ps = migrator_url_from_processes(process_lines, database, instance)
    if from_ps:
        return from_ps, "running migrator proxy"
    return default, RUNTIME_SOURCE


def alembic_url(url: str) -> str:
    """Alembic's env swaps asyncpg for psycopg; a bare postgresql:// needs it too."""
    parsed = make_url(url)
    if parsed.drivername == "postgresql":
        parsed = parsed.set(drivername="postgresql+psycopg")
    return parsed.render_as_string(hide_password=False)


def preflight_is_async(url: str) -> bool:
    return make_url(url).drivername == "postgresql+asyncpg"


def refusal(user: str) -> str:
    return (
        f"{user} cannot create tables in schema public, so migrations cannot run "
        "as this identity. Start the migrator proxy (mise run control-plane:db:proxy) "
        f"and rerun, or export {MIGRATOR_URL_ENV}."
    )


PREFLIGHT = sa.text(
    "select current_user, has_schema_privilege(current_user, 'public', 'CREATE')"
)


async def _schema_access_async(url: str) -> tuple[str, bool]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            row = (await connection.execute(PREFLIGHT)).one()
            return str(row[0]), bool(row[1])
    finally:
        await engine.dispose()


def schema_access(url: str) -> tuple[str, bool]:
    """(current_user, may CREATE in public) over the URL's own driver and options."""
    if preflight_is_async(url):
        return asyncio.run(_schema_access_async(url))
    engine = sa.create_engine(alembic_url(url))
    try:
        with engine.connect() as connection:
            row = connection.execute(PREFLIGHT).one()
            return str(row[0]), bool(row[1])
    finally:
        engine.dispose()


async def _project_queued_scores(url: str) -> int:
    """Project the score changes a migration left queued, one family per transaction,
    so no family waits for its next change; returns how many families it projected."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import ScoreRefreshQueue
    from ge_api.services.score_projection import drain

    parsed = make_url(url)
    if parsed.drivername in ("postgresql", "postgresql+psycopg"):
        parsed = parsed.set(drivername="postgresql+asyncpg")
    engine = create_async_engine(parsed)
    columns = (
        ScoreRefreshQueue.queue_id,
        ScoreRefreshQueue.task_org,
        ScoreRefreshQueue.task_name,
        ScoreRefreshQueue.job_id,
    )
    try:
        async with AsyncSession(engine) as session:
            families = (
                await session.execute(
                    sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
                    .where(ScoreRefreshQueue.failed_at.is_(None))
                    .distinct()
                )
            ).all()
        for org, name in families:
            async with AsyncSession(engine) as session, session.begin():
                queued = (
                    await session.execute(
                        sa.select(*columns).where(
                            ScoreRefreshQueue.task_org == org,
                            ScoreRefreshQueue.task_name == name,
                        )
                    )
                ).all()
                await drain(session, queued)
        return len(families)
    finally:
        await engine.dispose()


def _process_lines() -> list[str]:
    result = subprocess.run(
        ["ps", "-axo", "command"], check=False, capture_output=True, text=True
    )
    return result.stdout.splitlines()


def main() -> int:
    from ge_api.settings import DatabaseNotConfigured

    try:
        default = starting_database_url(os.environ)
    except DatabaseNotConfigured as exc:
        print(exc, file=sys.stderr)
        return 2
    url, source = choose_database_url(os.environ, _process_lines(), default)
    target = make_url(url)
    host = target.host or target.query.get("host")
    # A host-less URL with no instance is a local socket, migrated as written just as
    # before PR 583; the stale local `ge` is renamed ge_retired_20260904 (CONNECTION
    # LIMIT 0), and a localhost TCP URL was never limited to ge_test* here either.
    if source == RUNTIME_SOURCE and in_process_instance(url):
        # An in-process runtime URL: DDL needs the migrator identity, never the runtime.
        print(refusal(target.username or "the runtime user"), file=sys.stderr)
        return 2
    print(f"migrating {host or 'local socket'}/{target.database} ({source})")
    user, allowed = schema_access(url)
    if not allowed:
        print(refusal(user), file=sys.stderr)
        return 2
    print(f"as {user}")
    env = {**os.environ, "GE_API_DATABASE_URL": alembic_url(url)}
    for command in (["alembic", "upgrade", "head"], ["alembic", "current"]):
        completed = subprocess.run(command, env=env, check=False)
        if completed.returncode != 0:
            return completed.returncode
    projected = asyncio.run(_project_queued_scores(url))
    print(f"projected queued scores for {projected} task families")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
