"""List every Alembic migration file in chain order with its applied state.

Database URL resolution is `migrate.py`'s (GE_MIGRATE_DATABASE_URL, proxy, .env)."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import sqlalchemy as sa
from alembic.script import Script, ScriptDirectory
from alembic.script.revision import ResolutionError
from sqlalchemy.engine import make_url

VERSIONS_DIR = Path(__file__).resolve().parents[1] / "migrations" / "versions"


@dataclass(frozen=True)
class Migration:
    revision: str
    down_revision: str  # parents joined with "+" for a merge revision
    file: str
    summary: str


def script_directory(versions_dir: Path) -> ScriptDirectory:
    """Alembic's own revision graph over `versions_dir` (no env.py needed to walk)."""
    return ScriptDirectory(
        str(versions_dir.parent), version_locations=[str(versions_dir)]
    )


def _migration(script: Script) -> Migration:
    down = script.down_revision
    parents = "+".join(down) if isinstance(down, (tuple, list)) else (down or "")
    doc = (script.doc or "").strip().splitlines()
    return Migration(
        script.revision, parents, Path(script.path).name, (doc[0] if doc else "")[:72]
    )


def chain(scripts: ScriptDirectory) -> list[Migration]:
    """Base to head in Alembic's order; raises unless exactly one head exists."""
    heads = scripts.get_heads()
    if len(heads) != 1:
        names = ", ".join(
            f"{h} ({Path(scripts.get_revision(h).path).name})" for h in heads
        )
        raise ValueError(f"expected one head, found {len(heads)}: {names or 'none'}")
    walked = list(scripts.walk_revisions("base", "heads"))
    return [_migration(s) for s in reversed(walked)]


def applied_revisions(scripts: ScriptDirectory, current: str | None) -> set[str]:
    """`current` and every ancestor of it; empty when the database has no revision."""
    if current is None:
        return set()
    try:
        return {s.revision for s in scripts.iterate_revisions(current, "base")}
    except ResolutionError as exc:
        raise ValueError(
            f"database revision {current} is not in the migration chain"
        ) from exc


def render(ordered: list[Migration], applied: set[str] | None) -> str:
    lines = []
    pending = 0
    for i, m in enumerate(ordered, start=1):
        if applied is None:
            state = "?"
        elif m.revision in applied:
            state = "applied"
        else:
            state, pending = "PENDING", pending + 1
        lines.append(f"{i:>3}  {state:<8} {m.revision:<14} {m.file:<52} {m.summary}")
    tail = f"{len(ordered)} migrations, head {ordered[-1].revision}"
    if applied is not None:
        tail += f", {pending} pending"
    return "\n".join([*lines, tail])


def _migrate_module():
    spec = importlib.util.spec_from_file_location(
        "ge_migrate", Path(__file__).with_name("migrate.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def _in_process_revision(url: str, instance: str) -> str | None:
    """The revision read over the app's own Cloud SQL connection, as the URL's user."""
    from ge_api.db import cloud_sql
    from ge_api.settings import get_api_settings

    conn = await cloud_sql.connect_one(
        url, instance=instance, impersonate=get_api_settings().cloud_sql_impersonate
    )
    try:
        if not await conn.fetchval("select to_regclass('public.alembic_version')"):
            return None
        revision = await conn.fetchval("select version_num from alembic_version")
        return None if revision is None else str(revision)
    finally:
        await conn.close()


def database_revision(url: str, instance: str | None = None) -> str | None:
    """`alembic_version.version_num`, or None when the table does not exist yet;
    read in-process when `instance` names the Cloud SQL instance behind the URL."""
    if instance:
        return asyncio.run(_in_process_revision(url, instance))
    parsed = make_url(
        url
    )  # a sync engine here: asyncpg has no greenlet outside asyncio
    if parsed.drivername == "postgresql+asyncpg":
        parsed = parsed.set(drivername="postgresql+psycopg")
    engine = sa.create_engine(parsed)
    try:
        with engine.connect() as conn:
            if not sa.inspect(conn).has_table("alembic_version"):
                return None
            row = conn.execute(
                sa.text("select version_num from alembic_version")
            ).first()
            return None if row is None else str(row[0])
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--no-db", action="store_true", help="chain only, no database read"
    )
    parser.add_argument("--url", help="database URL (default: migrate.py's resolution)")
    args = parser.parse_args(argv)
    scripts = script_directory(VERSIONS_DIR)
    try:
        ordered = chain(scripts)
    except ValueError as exc:
        print(f"migration tree is broken: {exc}", file=sys.stderr)
        return 2
    applied: set[str] | None = None
    if not args.no_db:
        migrate = _migrate_module()
        if args.url:
            url, source = args.url, "--url"
        else:
            from ge_api.settings import DatabaseNotConfigured

            try:
                default = migrate.starting_database_url(os.environ)
            except DatabaseNotConfigured as exc:
                print(exc, file=sys.stderr)
                return 2
            url, source = migrate.choose_database_url(
                os.environ, migrate._process_lines(), default
            )
        try:
            # Only the runtime URL means in-process Cloud SQL; --url is read as written.
            runtime = source == migrate.RUNTIME_SOURCE
            instance = migrate.in_process_instance(url) if runtime else None
            current = database_revision(migrate.alembic_url(url), instance)
            applied = applied_revisions(scripts, current)
            print(f"database ({source}): {current or 'no alembic_version table'}")
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    print(render(ordered, applied))
    return 0


if __name__ == "__main__":
    sys.exit(main())
