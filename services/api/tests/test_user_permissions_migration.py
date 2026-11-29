"""The stored-permissions upgrade writes the list of every account stored before it."""

import sqlalchemy as sa
from alembic import command
from migration_seed import insert_migration_row
from sqlalchemy.orm import Session
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database
from ge_core.ports.identity import Role

BEFORE = "b6d2f8a4c1e7"
REVISION = "f3a91c7d2e58"
SIGNED_IN = ["audience:public", "audience:signed_in"]


def _seed(engine) -> str:
    """Store an owner, a reader, an admin and an inactive account, with one benchmark
    the owner shares with the reader and the inactive account, and return its id."""
    with Session(engine) as session:
        for name, role, active in (
            ("owner", Role.CONTRIBUTOR, True),
            ("reader", Role.CONTRIBUTOR, True),
            ("admin", Role.ADMIN, True),
            ("gone", Role.CONTRIBUTOR, False),
        ):
            insert_migration_row(
                session,
                "users",
                user_id=name,
                role=role,
                display_name=name,
                is_active=active,
            )
        benchmark = insert_migration_row(
            session,
            "custom_benchmarks",
            owner_id="owner",
            name="held",
            domain_keys=[],
            capability_keys=[],
            taxonomy_version="v1",
        )["benchmark_id"]
        for user in ("reader", "gone"):
            insert_migration_row(
                session,
                "custom_benchmark_shares",
                benchmark_id=benchmark,
                user_id=user,
                granted_by="owner",
            )
        session.commit()
    return str(benchmark)


def test_the_upgrade_writes_the_keys_of_every_account_stored_before_it(
    database_url,
) -> None:
    """An account stored before the revision holds its keys once the upgrade ends, and
    an inactive one keeps an empty list its generation never counted."""
    with temporary_migrated_database(database_url, purpose="permissions-old") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            benchmark = _seed(engine)

            command.upgrade(config, REVISION)

            with engine.connect() as connection:
                stored = {
                    user: (keys, generation)
                    for user, keys, generation in connection.execute(
                        sa.text(
                            "SELECT user_id, permissions, permissions_generation"
                            " FROM users"
                        )
                    ).tuples()
                }
            assert stored == {
                "owner": (
                    [
                        *SIGNED_IN,
                        "user:owner",
                        f"bench_owner:{benchmark}",
                        f"bench:{benchmark}",
                    ],
                    1,
                ),
                "reader": ([*SIGNED_IN, "user:reader", f"bench:{benchmark}"], 1),
                "admin": ([*SIGNED_IN, "audience:evidence", "user:admin"], 1),
                "gone": ([], 0),
            }
        finally:
            engine.dispose()
