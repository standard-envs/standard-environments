"""The heal revision gives each saved benchmark group with no board row the row a drain
would insert, unmarked, and leaves a group that has a row of any partition as it is."""

from pathlib import Path
from runpy import run_path
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import command
from migration_seed import insert_migration_row
from sqlalchemy.orm import Session
from test_benchmark_share_queue_migration import _benchmark
from test_migrations import _alembic_config
from test_replacement_failure_messages_migration import _seed_user
from test_task_share_queue_migration import _task

from ge_api.testing import temporary_migrated_database

BEFORE = "4562dbcff2e7"
REVISION = "f6b967361a4f"
LEGACY = UUID(int=0)
#: The statement the revision runs, loaded from it so no test keeps a copy.
HEAL = run_path(
    str(
        Path(__file__).parents[1]
        / "migrations/versions/20261126_heal_holed_group_boards.py"
    )
)["HEAL"]
BOARDS = (
    "SELECT benchmark_id, group_id, partition_id, board_id FROM analyze_group_stats"
)


def _group(session: Session, benchmark: UUID, position: int) -> UUID:
    """Store a saved group of *benchmark* at *position* and return its id."""
    group = uuid4()
    insert_migration_row(
        session,
        "leaderboard_groups",
        group_id=group,
        custom_benchmark_id=benchmark,
        kind="benchmark",
        position=position,
        definition={},
    )
    return group


def _board(session: Session, benchmark: UUID, group: UUID, partition: str) -> None:
    """Store *group*'s board row of *partition*, with nothing built."""
    insert_migration_row(
        session,
        "analyze_group_stats",
        benchmark_id=benchmark,
        group_id=group,
        partition_id=partition,
        trial_ids=[],
        run_group_ids=[],
    )


# Review finding shown invalid (2026-11-26): the sibling migration tests leave `engine`
# untyped (test_benchmark_share_queue_migration.py:79), mypy passes on this file, and
# tests here import each other's helpers throughout.
def _seed(engine) -> dict[str, UUID]:
    """Store benchmarks whose groups have a board row, lack one or split theirs over
    partitions, and return the ids the test names."""
    with Session(engine) as session:
        _seed_user(session, "owner")
        task = _task(session, "family")
        saved = _benchmark(session, "saved", [task])
        built, holed, split = (_group(session, saved, n) for n in range(3))
        _board(session, saved, built, "")
        _board(session, saved, split, "p1")
        _board(session, saved, split, "p2")
        legacy_holed = _benchmark(session, "legacy-holed", [task])
        legacy_built = _benchmark(session, "legacy-built", [task])
        _board(session, legacy_built, LEGACY, "")
        session.commit()
    return {
        "saved": saved,
        "holed": holed,
        "legacy_holed": legacy_holed,
    }


def test_the_upgrade_inserts_the_missing_row_of_each_saved_group_and_nothing_else(
    database_url,
) -> None:
    """A stored or legacy group with no row gets an empty unmarked one, a group with any
    row keeps its rows and board ids, and a second run inserts none."""
    with temporary_migrated_database(database_url, purpose="heal-groups") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            ids = _seed(engine)
            with engine.connect() as connection:
                before = {
                    (b, g, p): board
                    for b, g, p, board in connection.execute(sa.text(BOARDS))
                }

            command.upgrade(config, REVISION)

            with engine.connect() as connection:
                after = {
                    (b, g, p): board
                    for b, g, p, board in connection.execute(sa.text(BOARDS))
                }
                healed = [board for key, board in after.items() if key not in before]
                built = connection.execute(
                    sa.text(
                        "SELECT trial_ids, run_group_ids, page_id"
                        " FROM analyze_group_stats WHERE board_id = ANY(:ids)"
                    ),
                    {"ids": healed},
                ).all()
                parts = connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM analyze_board_parts"
                        " WHERE board_id = ANY(:ids)"
                    ),
                    {"ids": healed},
                )
            assert set(after) - set(before) == {
                (ids["saved"], ids["holed"], ""),
                (ids["legacy_holed"], LEGACY, ""),
            }
            assert {key: after[key] for key in before} == before
            assert built == [([], [], None)] * 2
            assert not parts
            with engine.begin() as connection:
                assert connection.execute(sa.text(HEAL)).rowcount == 0
        finally:
            engine.dispose()
