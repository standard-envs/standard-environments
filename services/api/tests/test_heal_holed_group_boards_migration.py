"""The heal revision gives each saved benchmark group with no board row the row a drain
would insert, unmarked, and leaves a group that has a row of any partition as it is."""

import asyncio
from pathlib import Path
from runpy import run_path
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import command
from migration_seed import insert_migration_row
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session
from test_benchmark_sharing_authoring_locks import _wait_locked
from test_migrations import _alembic_config
from test_replacement_failure_messages_migration import _seed_user
from test_task_share_queue_migration import _task

from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.services.leaderboard_groups import saved_groups, stored_definition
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
DEFINITIONS = (
    "SELECT definition FROM leaderboard_groups"
    " WHERE custom_benchmark_id = :b ORDER BY position"
)


def _definition(group: UUID, position: int) -> dict:
    """The definition production stores for the saved group *group* at *position*."""
    model = LeaderboardComparisonGroup(group_id=group, name=f"Group {position + 1}")
    return stored_definition(model, [])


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
        definition=_definition(group, position),
    )
    return group


def _dataset_group(session: Session) -> None:
    """Store a dataset's published group, which `leaderboard_groups` holds beside the
    benchmark groups and which has no benchmark to give a board row to."""
    dataset, group = uuid4(), uuid4()
    insert_migration_row(
        session,
        "datasets",
        dataset_id=dataset,
        name="migration/heal",
        org="migration",
        version="1",
        content_hash="heal",
        task_count=0,
        harbor_payload={},
    )
    insert_migration_row(
        session,
        "canonical_dataset_publications",
        dataset_id=dataset,
        name="migration/heal",
        version="1",
        source_revision_kind="opaque",
        source_revision_value="migration",
        manifest_digest="sha256:" + "a" * 64,
        manifest_format="ge.harbor-dataset-manifest/v1",
        converter_name="migration",
        converter_version="1",
        converter_mapping_digest="sha256:" + "b" * 64,
        harbor_version="test",
        source_upstream="urn:migration:heal",
        license_expression="UNKNOWN",
        notices=[],
        created_by="owner",
    )
    insert_migration_row(
        session,
        "leaderboard_groups",
        group_id=group,
        dataset_id=dataset,
        kind="public",
        position=0,
        definition=_definition(group, 0),
    )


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


def _benchmark(session: Session, name: str, members: list[UUID]) -> UUID:
    """Seed a benchmark owned by `owner` over *members*, pinned to their digests."""
    benchmark_id = insert_migration_row(
        session,
        "custom_benchmarks",
        owner_id="owner",
        name=name,
        domain_keys=[],
        capability_keys=[],
        taxonomy_version="v1",
    )["benchmark_id"]
    for ordinal, task_id in enumerate(members):
        digest = session.scalar(
            sa.text("SELECT digest FROM tasks WHERE task_id = :id"), {"id": task_id}
        )
        insert_migration_row(
            session,
            "custom_benchmark_tasks",
            benchmark_id=benchmark_id,
            ordinal=ordinal,
            task_id=task_id,
            task_digest=digest,
        )
    return benchmark_id


# Review finding shown invalid (2026-11-26): the sibling migration tests leave `engine`
# untyped, mypy passes on this file, and
# tests here import each other's helpers throughout.
def _seed(engine) -> dict[str, UUID]:
    """Store benchmarks whose groups have a board row, lack one or split theirs over
    partitions, and a dataset's group, and return the ids the test names."""
    with Session(engine) as session:
        _seed_user(session, "owner")
        _dataset_group(session)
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
                seeded = connection.scalars(
                    sa.text(DEFINITIONS), {"b": ids["saved"]}
                ).all()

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
                stored = connection.scalars(
                    sa.text(DEFINITIONS), {"b": ids["saved"]}
                ).all()
            groups = saved_groups(list(seeded))
            assert ids["holed"] in {g.group_id for g in groups}
            assert list(seeded) == [stored_definition(g, []) for g in groups]
            assert stored == seeded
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


async def _heal_during_delete(url: str, engine, benchmark: UUID) -> int:
    """Run `HEAL` while another connection holds an uncommitted delete of *benchmark*,
    commit it once the heal waits on it, and return the rows the heal inserted."""
    watcher = create_async_engine(url, isolation_level="AUTOCOMMIT")
    delete, heal = engine.connect(), engine.connect()
    pending = None
    try:
        pid = heal.scalar(sa.text("SELECT pg_backend_pid()"))
        delete.execute(
            sa.text("DELETE FROM custom_benchmarks WHERE benchmark_id = :b"),
            {"b": benchmark},
        )
        pending = asyncio.create_task(
            asyncio.to_thread(lambda: heal.execute(sa.text(HEAL)).rowcount)
        )
        async with watcher.connect() as watch:
            await _wait_locked(watch, pid, pending)
        delete.commit()
        healed = await pending
        heal.commit()
        return healed
    finally:
        delete.rollback()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        delete.close()
        heal.close()
        await watcher.dispose()


def test_the_heal_waits_for_a_benchmark_delete_and_skips_that_benchmark(
    database_url,
) -> None:
    """A delete in flight when the heal runs ends first: the heal waits on it and skips
    that benchmark instead of failing the migrate stage on a key that is gone."""
    with temporary_migrated_database(database_url, purpose="heal-delete") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            ids = _seed(engine)
            healed = asyncio.run(_heal_during_delete(url, engine, ids["saved"]))
            with engine.connect() as connection:
                keys = {(b, g, p) for b, g, p, _ in connection.execute(sa.text(BOARDS))}
            assert healed == 1
            assert (ids["legacy_holed"], LEGACY, "") in keys
            assert not [key for key in keys if key[0] == ids["saved"]]
        finally:
            engine.dispose()
