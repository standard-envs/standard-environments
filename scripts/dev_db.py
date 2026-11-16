"""Seed an isolated `ge_test*` database with the dev identities the dev header signs in.

`mise run dev:db` runs it after migrating; the runbook is
okf/runbooks/isolated-worktree-dev-stack.md.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy.dialects.postgresql import insert  # noqa: E402
from sqlalchemy.engine import URL, make_url  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ge_api.db.tables import User, UserCapability  # noqa: E402
from ge_core.adapters.dev_identity import DEFAULT_FIXTURES  # noqa: E402

#: The hosts `services/zero/src/launcher.ts` accepts for a local database.
LOOPBACK = {"localhost", "127.0.0.1", "::1", "[::1]"}


class Refused(Exception):
    """A database these dev scripts will not touch; the message says why."""


def local_test_url(database_url: str) -> URL:
    """*database_url* when it names a loopback `ge_test*` database, refused first with
    the launcher's own words when the launcher would refuse it."""
    url = make_url(database_url)
    # Review note (2026-11-16): a loopback tunnel to a shared ge_test database passes,
    # and stands: this is the spec's refusal (its tests 2 and 5), Database rule 3 bars
    # side proxies, and no shared database carries a `ge_test` name.
    if url.host not in LOOPBACK:
        raise Refused("Non-local databases require the in-process Cloud SQL connector")
    if not (url.database or "").startswith("ge_test"):
        raise Refused("Local Zero requires a ge_test database")
    return url


async def seed_identities(session: AsyncSession) -> None:
    """Write each dev identity as a `users` row with its grants, so what reads `users`
    (Zero's authorize among them) knows it; rows already there stay as they are."""
    await session.execute(
        insert(User)
        .values(
            [
                {"user_id": p.user_id, "role": p.role, "display_name": p.display_name}
                for p in DEFAULT_FIXTURES
            ]
        )
        .on_conflict_do_nothing()
    )
    await session.execute(
        insert(UserCapability)
        .values(
            [
                {"user_id": p.user_id, "capability": capability}
                for p in DEFAULT_FIXTURES
                for capability in sorted(p.capabilities)
            ]
        )
        .on_conflict_do_nothing()
    )


async def _seed(url: URL) -> None:
    """Seed *url* in one committed transaction."""
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine)() as session, session.begin():
            await seed_identities(session)
    finally:
        await engine.dispose()


def main(argv: Sequence[str]) -> int:
    """Seed the database `dev:db` just migrated, after refusing any other kind."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database_url")
    args = parser.parse_args(argv)
    try:
        url = local_test_url(args.database_url)
    except Refused as refusal:
        print(f"dev db: {refusal}", flush=True)
        return 1
    asyncio.run(_seed(url))
    names = ", ".join(p.user_id for p in DEFAULT_FIXTURES)
    print(f"dev db: dev identities present: {names}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
