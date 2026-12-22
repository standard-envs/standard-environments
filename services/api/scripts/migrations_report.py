"""List every Alembic migration file in chain order with its applied state.

Database URL resolution is `migrate.py`'s (GE_MIGRATE_DATABASE_URL, proxy, .env)."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import sys
from collections.abc import Sequence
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
    """Base to heads in Alembic's order; raises if any branch has multiple tips."""
    heads = scripts.get_heads()
    if not heads:
        raise ValueError("expected one head, found 0: none")
    # Review (PR 4384), shown invalid: two unlabelled tips mean the public chain
    # forked (forbidden by Dependencies rule 3); hosted revisions carry their
    # branch label propagated by Alembic, so failing loudly here is intended.
    by_branch: dict[frozenset[str], list[str]] = {}
    for head in heads:
        rev = scripts.get_revision(head)
        assert rev is not None
        by_branch.setdefault(frozenset(rev.branch_labels), []).append(head)
    for branch_heads in by_branch.values():
        if len(branch_heads) > 1:
            names = ", ".join(
                f"{h} ({Path(scripts.get_revision(h).path).name})" for h in branch_heads
            )
            raise ValueError(
                f"expected one head per branch, found {len(branch_heads)}: {names}"
            )
    walked = list(scripts.walk_revisions("base", "heads"))
    return [_migration(s) for s in reversed(walked)]


def effective_heads(scripts: ScriptDirectory) -> tuple[str, ...]:
    """Sorted effective heads matching what `alembic upgrade heads` writes."""
    return tuple(sorted(scripts.get_heads(consider_depends_on=True)))


def applied_revisions(
    scripts: ScriptDirectory, current: str | Sequence[str] | None
) -> set[str]:
    """`current` revision(s) and every ancestor; empty when database has none."""
    if current is None:
        return set()
    targets = (current,) if isinstance(current, str) else tuple(current)
    applied: set[str] = set()
    for rev in targets:
        try:
            applied.update(s.revision for s in scripts.iterate_revisions(rev, "base"))
        except ResolutionError as exc:
            raise ValueError(
                f"database revision {rev} is not in the migration chain"
            ) from exc
    return applied


def render(
    ordered: list[Migration],
    applied: set[str] | None,
    heads: Sequence[str] | None = None,
) -> str:
    """Format the ordered migrations and summary tail with effective head(s)."""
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
    shown = tuple(heads) if heads is not None else (ordered[-1].revision,)
    head_text = f"head {shown[0]}" if len(shown) == 1 else f"heads {','.join(shown)}"
    tail = f"{len(ordered)} migrations, {head_text}"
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


async def _in_process_revisions(url: str, instance: str) -> tuple[str, ...] | None:
    """All `alembic_version` rows over in-process Cloud SQL, or None if absent."""
    from ge_api.db import cloud_sql
    from ge_api.settings import get_api_settings

    conn = await cloud_sql.connect_one(
        url, instance=instance, impersonate=get_api_settings().cloud_sql_impersonate
    )
    try:
        if not await conn.fetchval("select to_regclass('public.alembic_version')"):
            return None
        rows = await conn.fetch("select version_num from alembic_version")
        return tuple(sorted(str(row[0]) for row in rows if row[0] is not None))
    finally:
        await conn.close()


def database_revisions(url: str, instance: str | None = None) -> tuple[str, ...] | None:
    """Sorted `alembic_version.version_num` rows, or None when the table is absent."""
    if instance:
        return asyncio.run(_in_process_revisions(url, instance))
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
            rows = conn.execute(
                sa.text("select version_num from alembic_version")
            ).scalars()
            return tuple(sorted(str(r) for r in rows if r is not None))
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
            current = database_revisions(migrate.alembic_url(url), instance)
            applied = applied_revisions(scripts, current)
            shown_db = (
                ", ".join(current)
                if current
                else "no applied revisions"
                if current is not None
                else "no alembic_version table"
            )
            print(f"database ({source}): {shown_db}")
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    print(render(ordered, applied, heads=effective_heads(scripts)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
