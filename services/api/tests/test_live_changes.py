"""Live changes: triggers name subjects on commit, the hub wakes only their streams,
and a stream hears only the subjects its viewer may read."""

from __future__ import annotations

import asyncio
import importlib.util
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyses_api import OWNER, STRANGER, _custom_run_group
from test_analysis_deletion_api import _analysis
from test_trial_stream_invalidation import _FakeListenerConnection, _wait_until

import ge_api.services.task_share_invalidation as invalidation_module
from ge_api.db.tables import (
    AnalyzeGroupStats,
    CustomBenchmark,
    GcpZoneStockout,
    Job,
    JobGatewayRoute,
    JobSubmission,
    RunGroup,
    RunGroupPlacementDecision,
    Trial,
    TrialReward,
    User,
)
from ge_api.routers import live as live_router
from ge_api.schemas import BenchmarkLeaderboardPage
from ge_api.services import analyze_parts, live_changes
from ge_api.services.activity import PLUGIN_USE_SOURCES
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import LIVE_CHANNEL, LiveWakes, readable_subjects
from ge_api.services.run_group_summaries import store_run_group
from ge_api.services.run_groups import _run_group_reads
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_core.models.trial import CredentialSource
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261103_live_changes_notify.py"
)


USER_RUNS_MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261106_live_user_runs.py"
)


DROP_STUDIO_PROGRESS_MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261107_drop_studio_progress.py"
)


RETRY_MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261114_live_run_group_retry.py"
)


def _registry(migration: Path, name: str) -> Any:
    """A migration's table registry, read from the migration itself."""
    spec = importlib.util.spec_from_file_location(migration.stem, migration)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, name)


def _live_tables() -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """The live tables and the columns each one's subjects hear, less columns a later
    migration dropped (it names them, so no test repeats the list)."""
    dropped = {
        n for n, _ in _registry(DROP_STUDIO_PROGRESS_MIGRATION, "PROGRESS_COLUMNS")
    }
    return tuple(
        (table, select, tuple(c for c in columns if c not in dropped))
        for table, select, columns in _registry(MIGRATION, "LIVE_TABLES")
    )


@asynccontextmanager
async def _heard(engine) -> AsyncIterator[asyncio.Queue[str]]:
    """The subjects that committed writes send while this listens, in order."""
    async with engine.connect() as listening:
        raw = (await listening.get_raw_connection()).driver_connection
        heard: asyncio.Queue[str] = asyncio.Queue()

        def hear(_connection, _pid, _channel: str, payload: str) -> None:
            """Keep each subject sent."""
            heard.put_nowait(payload)

        await raw.add_listener(LIVE_CHANNEL, hear)
        yield heard


async def _sent(writer: AsyncSession, heard: asyncio.Queue[str]) -> list[str]:
    """What the writes committed so far sent, up to a marker sent after them."""
    await writer.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, "end")))
    await writer.commit()
    sent: list[str] = []
    while (subject := await asyncio.wait_for(heard.get(), timeout=5)) != "end":
        sent.append(subject)
    return sent


def _job(owner: str) -> JobSubmission:
    """A queued job with no task, readable only by its submitter."""
    return JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=owner,
        task_id=None,
        status=RunStatus.PENDING,
        harbor_job_config={},
        estimated_usd=None,
    )


def test_a_model_setting_edit_wakes_the_endpoint_list() -> None:
    """Sampling and quantization edits change what the endpoint list shows."""
    (watched,) = [c for table, _, c in _live_tables() if table == "endpoint_models"]
    settings = {"declared_quantization", "quantization", "sampling_reasoning"}
    settings |= {"sampling_temperature", "sampling_top_k", "sampling_top_p"}
    assert settings <= set(watched)


def test_a_pause_resume_or_reopen_wakes_the_group_pages() -> None:
    """Cancel, pause, resume and reopen each write a run-group column pages show."""
    (watched,) = [c for table, _, c in _live_tables() if table == "run_groups"]
    assert {"cancel_requested_at", "paused_at", "reopened_at"} <= set(watched)


def test_a_task_deletion_that_shrinks_a_group_wakes_its_pages() -> None:
    """`_shrink_run_groups` rewrites a surviving group's task and trial counts."""
    (watched,) = [c for table, _, c in _live_tables() if table == "run_groups"]
    assert {"selected_task_count", "planned_trial_count"} <= set(watched)


def test_a_publication_wakes_the_imports_page() -> None:
    """The imports page shows Open benchmark once a run stores its publication id."""
    (watched,) = [
        c for table, _, c in _live_tables() if table == "dataset_pipeline_runs"
    ]
    assert "publication_dataset_id" in watched


async def _subjects(
    session: AsyncSession, table: str, written: str, tables=None
) -> set[str]:
    """The subjects a registry's query (`LIVE_TABLES` unless given) names for one
    written row of *table*."""
    query = {name: subjects for name, subjects, _ in tables or _live_tables()}[table]
    return set(
        await session.scalars(
            sa.text(
                f"SELECT t.subject FROM ({written}) AS r "
                f"CROSS JOIN LATERAL ({query}) AS t(subject)"
            )
        )
    )


async def _shadow(session: AsyncSession, table: str, columns: str, *rows) -> None:
    """A temporary *table* holding only the columns a subject join reads."""
    await session.execute(sa.text(f"CREATE TEMP TABLE {table} ({columns})"))
    for row in rows:
        values = ", ".join(f"CAST('{v}' AS {t})" for v, t in row)
        await session.execute(sa.text(f"INSERT INTO {table} VALUES ({values})"))


async def test_a_retried_slots_job_names_the_group_it_runs_for(session) -> None:
    """A retry's job joins its group only through attempt executions, never
    `run_group_jobs`, so its writes, trials and grades still wake the group."""
    group, job, trial = uuid4(), uuid4(), uuid4()
    await _shadow(session, "run_group_jobs", "group_id uuid, job_id uuid")
    await _shadow(
        session,
        "run_group_attempt_executions",
        "group_id uuid, job_id uuid",
        ((group, "uuid"), (job, "uuid")),
    )
    await _shadow(
        session,
        "trials",
        "trial_id uuid, job_id uuid",
        ((trial, "uuid"), (job, "uuid")),
    )
    job_id, trial_id = f"CAST('{job}' AS uuid)", f"CAST('{trial}' AS uuid)"
    rows = {
        "job_submissions": f"SELECT {job_id} AS job_id, 'o' AS submitted_by",
        "trials": f"SELECT {trial_id} AS trial_id, {job_id} AS job_id",
        "trial_grades": f"SELECT {trial_id} AS run_trial_id",
    }
    for table, written in rows.items():
        assert f"run_group:{group}" in await _subjects(session, table, written), table


async def test_placement_and_stockout_writes_wake_the_groups_they_change(
    session,
) -> None:
    """A group's pacing decision wakes it; a zone stockout wakes each group whose
    decision is in that zone's region for that machine shape, and no other."""
    hit, other_shape, other_region = uuid4(), uuid4(), uuid4()
    await _shadow(
        session,
        "run_group_placement_decisions",
        "group_id uuid, region text, machine_type text",
        ((hit, "uuid"), ("us-east1", "text"), ("n2-standard-4", "text")),
        ((other_shape, "uuid"), ("us-east1", "text"), ("c2d-standard-4", "text")),
        ((other_region, "uuid"), ("us-east4", "text"), ("n2-standard-4", "text")),
    )
    decided = f"SELECT CAST('{hit}' AS uuid) AS group_id"
    assert await _subjects(session, "run_group_placement_decisions", decided) == {
        f"run_group:{hit}"
    }
    stockout = "SELECT 'us-east1-b' AS zone, 'n2-standard-4' AS machine_type"
    assert await _subjects(session, "gcp_zone_stockouts", stockout) == {
        f"run_group:{hit}"
    }


@pytest.mark.parametrize("row", _live_tables(), ids=lambda row: row[0])
async def test_every_table_row_names_real_columns_and_has_its_triggers(
    session: AsyncSession, row
) -> None:
    """A wrong column in a subject query would fail every write to that table."""
    table, subjects, columns = row
    await session.execute(sa.text(f"SELECT {', '.join(columns)} FROM {table} LIMIT 0"))
    await session.execute(
        sa.text(
            f"SELECT t.subject FROM (SELECT * FROM {table} LIMIT 0) AS r "
            f"CROSS JOIN LATERAL ({subjects}) AS t(subject)"
        )
    )
    triggers = (
        await session.scalars(
            sa.text(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) "
                "AND tgname LIKE 'live_change_%' ORDER BY tgname"
            ),
            {"t": table},
        )
    ).all()
    if not columns:  # Insert and delete only: no column to watch on an update.
        assert triggers == ["live_change_write"]
        return
    assert triggers == ["live_change_update", "live_change_write"]
    watched = await session.scalar(
        sa.text(
            "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
            "WHERE tgrelid = CAST(:t AS regclass) AND tgname = 'live_change_update'"
        ),
        {"t": table},
    )
    assert all(f"new.{column}" in watched.lower() for column in columns), watched


async def test_activity_hears_every_table_it_counts(session: AsyncSession) -> None:
    """The installed `activity` triggers match what Settings > Activity reads: a write
    trigger on each counted table, and an update trigger on each in-flight status."""
    counted: dict[str, str | None] = {
        JobSubmission.__tablename__: JobSubmission.status.key
    }
    for source in PLUGIN_USE_SOURCES:
        [read] = sa.select(source.created).get_final_froms()
        counted[read.description] = None if source.status is None else source.status.key
    rows = await session.execute(
        sa.text(
            "SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid) "
            "FROM pg_trigger WHERE tgname LIKE 'live_activity_%'"
        )
    )
    written: set[str] = set()
    watched: dict[str, str] = {}
    for table, name, definition in rows:
        if name == "live_activity_write":
            assert "insert or delete" in definition.lower(), definition
            written.add(table)
        else:
            [column] = re.findall(r"old\.(\w+) is distinct from", definition.lower())
            watched[table] = column
    assert written == set(counted)
    assert watched == {table: column for table, column in counted.items() if column}


async def test_only_the_owner_hears_activity(session, users) -> None:
    """`activity` names no row, so the owner check REST makes is made at subscribe."""
    for who, expected in (
        ("dev-admin", {"activity"}),
        ("dev-dev", set()),
        ("dev-contributor", set()),
    ):
        viewer = await DatabasePrincipalRepository.read_principal(session, who)
        assert viewer is not None
        heard = await readable_subjects(session, viewer, ["activity", "activity:x"])
        assert heard == expected, who


async def test_a_committed_status_change_names_its_job_and_owner(isolated_engine):
    """A watched column notifies each subject once at commit; an unwatched one, none.
    A status change also wakes Settings > Activity and Studio loads (9f3d7a2c4e61)."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        job = _job("owner")
        seed.add(job)
        await seed.commit()
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            for status in (RunStatus.RUNNING, RunStatus.SUCCEEDED):
                await writer.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == job.job_id)
                    .values(status=status)
                )
            await writer.commit()
        subjects = {await asyncio.wait_for(heard.get(), timeout=5) for _ in range(4)}
        assert subjects == {
            f"job:{job.job_id}",
            "user:owner",
            "activity",
            "studio-in-use:jobs",
        }
        async with factory() as writer:
            await writer.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .values(attempts=JobSubmission.attempts + 1)
            )
            await writer.commit()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), timeout=0.3)


async def test_a_published_benchmarks_changes_wake_community_lists(isolated_engine):
    """Publishing, editing and unpublishing a benchmark each send `community` at commit;
    a private benchmark's edit sends nothing."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark = CustomBenchmark(
            owner_id="owner",
            name="community-live",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add(benchmark)
        await seed.commit()

    async def write(**values) -> None:
        """Commit one update to the benchmark row."""
        async with factory() as writer:
            await writer.execute(
                sa.update(CustomBenchmark)
                .where(CustomBenchmark.benchmark_id == benchmark.benchmark_id)
                .values(**values)
            )
            await writer.commit()

    async with _heard(isolated_engine) as heard:
        await write(name="renamed while private")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), timeout=0.3)
        for values in (
            {"visibility": "public", "published_at": sa.func.now()},
            {"name": "renamed while published"},
            {"visibility": "private", "published_at": None},
        ):
            await write(**values)
            assert await asyncio.wait_for(heard.get(), timeout=5) == "community"


async def test_a_finished_leaderboard_build_wakes_a_page_waiting_on_it(
    isolated_engine,
):
    """A Building page waits on `leaderboard:<owner>`: a marked placeholder sends
    nothing; a build clearing the mark sends it, new page or not, as a delete does."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark = CustomBenchmark(
            owner_id="owner",
            name="leaderboard-live",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add(benchmark)
        await seed.commit()
    page = BenchmarkLeaderboardPage(
        items=[],
        total=0,
        limit=50,
        offset=0,
        benchmark_id=benchmark.benchmark_id,
        revision="sha256:" + "0" * 64,
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
    ).model_dump(mode="json")
    woke = [f"leaderboard:{benchmark.benchmark_id}"]
    async with _heard(isolated_engine) as heard, factory() as writer:
        row = AnalyzeGroupStats(
            benchmark_id=benchmark.benchmark_id,
            group_id=uuid4(),
            partition_id="",
            trial_ids=[],
            run_group_ids=[],
        )
        writer.add(row)
        await writer.flush()
        await analyze_parts.mark_boards(
            writer, [row.board_id], analyze_parts.DEFINITION
        )
        assert await _sent(writer, heard) == []

        async def build(stored: Any) -> list[str]:
            """Clear the board's mark with *stored* as its page, as a build commits."""
            (digest, _why) = (await analyze_parts.marks_of(writer, [row.board_id]))[
                row.board_id
            ]
            row.page = stored
            assert await analyze_parts.clear_mark(writer, row.board_id, digest)
            return await _sent(writer, heard)

        assert await build(page) == woke
        # A changed definition that leaves the page as it was writes no page column.
        await analyze_parts.mark_boards(
            writer, [row.board_id], analyze_parts.DEFINITION
        )
        assert await _sent(writer, heard) == []
        assert await build(dict(page)) == woke
        # A rebuild that finds the group unavailable deletes its row instead.
        await writer.delete(row)
        await writer.flush()
        assert await _sent(writer, heard) == woke
        triggers = await writer.execute(
            sa.text(
                "SELECT tgname, tgrelid::regclass::text FROM pg_trigger "
                "WHERE tgname LIKE 'live_leaderboard_%'"
            )
        )
        assert set(triggers.tuples()) == {
            ("live_leaderboard_built", "analyze_board_parts"),
            *(
                ("live_leaderboard_gone", table)
                for table in (
                    "analyze_group_stats",
                    "analyze_dataset_stats",
                    "analyze_model_stats",
                    "analyze_dataset_model_stats",
                )
            ),
        }


async def test_a_purge_names_its_job_and_owner(isolated_engine):
    """A purge or owned-run delete stamps `purged_at`; open run lists drop that row."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        job = _job("owner")
        seed.add(job)
        await seed.commit()
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            await writer.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .values(purged_at=sa.func.now())
            )
            await writer.commit()
        subjects = {await asyncio.wait_for(heard.get(), timeout=5) for _ in range(3)}
        assert subjects == {f"job:{job.job_id}", "user:owner", "user_runs:owner"}


async def test_a_run_list_hears_a_run_appear_finish_and_go(isolated_engine) -> None:
    """`user_runs` fires once for each change a run list shows, and stays silent as a
    job moves in between: that is the job's own subject."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    job = _job("owner")
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    async with _heard(isolated_engine) as heard, factory() as writer:
        writer.add(job)
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(update.values(status=RunStatus.RUNNING))
        await writer.execute(update.values(wait_reason="capacity"))
        await writer.commit()
        moved = await _sent(writer, heard)
        assert f"job:{job.job_id}" in moved
        assert "user_runs:owner" not in moved

        await writer.execute(
            update.values(status=RunStatus.SUCCEEDED, finished_at=sa.func.now())
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(update.values(purged_at=sa.func.now()))
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == job.job_id)
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1


async def test_a_run_list_hears_a_stage_move_but_not_a_status_move(
    isolated_engine,
) -> None:
    """`job_stage` fires when the columns a stage chip reads move, and stays silent on
    a status move, which Zero carries to the list with no read."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    job = _job("owner")
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    stage = f"job_stage:{job.job_id}"
    async with _heard(isolated_engine) as heard, factory() as writer:
        writer.add(job)
        await writer.commit()
        assert stage not in await _sent(writer, heard)

        await writer.execute(update.values(status=RunStatus.RUNNING))
        await writer.commit()
        assert stage not in await _sent(writer, heard)

        await writer.execute(update.values(wait_reason="capacity"))
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1

        await writer.execute(update.values(external_ref="batch/projects/p/jobs/j"))
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1

        # An active row also shows a cancel request and its last error from REST.
        await writer.execute(update.values(cancel_requested_at=sa.func.now()))
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1

        await writer.execute(update.values(last_error="waiting for Temporal"))
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1

        # A finish brings the row's final REST fields; `user_runs` tells only its owner.
        await writer.execute(
            update.values(status=RunStatus.SUCCEEDED, finished_at=sa.func.now())
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count(stage) == 1


async def test_a_retry_state_hears_the_groups_of_each_written_row(session) -> None:
    """A retry's job, its Harbor row, route, trials and rewards name the group they run
    for, as do a trial-page regrade of its trial and that regrade's trials, rewards."""
    group, job, trial, slot = uuid4(), uuid4(), uuid4(), uuid4()
    regrade, regraded = uuid4(), uuid4()
    await _shadow(session, "run_group_jobs", "group_id uuid, job_id uuid")
    await _shadow(
        session,
        "run_group_attempt_executions",
        "group_id uuid, job_id uuid",
        ((group, "uuid"), (job, "uuid")),
    )
    await _shadow(
        session,
        "run_group_attempt_slots",
        "slot_id uuid, group_id uuid",
        ((slot, "uuid"), (group, "uuid")),
    )
    await _shadow(
        session,
        "trials",
        "trial_id uuid, job_id uuid",
        ((trial, "uuid"), (job, "uuid")),
        ((regraded, "uuid"), (regrade, "uuid")),
    )
    await _shadow(
        session,
        "job_submissions",
        "job_id uuid, retry_of_trial_id uuid",
        ((regrade, "uuid"), (trial, "uuid")),
    )

    def uid(value) -> str:
        """*value* as a uuid literal."""
        return f"CAST('{value}' AS uuid)"

    rows = {
        "job_submissions": [
            f"SELECT {uid(job)} AS job_id, CAST(NULL AS uuid) AS retry_of_trial_id",
            f"SELECT {uid(regrade)} AS job_id, {uid(trial)} AS retry_of_trial_id",
        ],
        "jobs": [f"SELECT {uid(j)} AS job_id" for j in (job, regrade)],
        "job_gateway_routes": [f"SELECT {uid(j)} AS job_id" for j in (job, regrade)],
        "trials": [
            f"SELECT {uid(t)} AS trial_id, {uid(j)} AS job_id"
            for t, j in ((trial, job), (regraded, regrade))
        ],
        "trial_rewards": [f"SELECT {uid(t)} AS trial_id" for t in (trial, regraded)],
        "run_groups": [f"SELECT {uid(group)} AS group_id"],
        "run_group_attempt_executions": [f"SELECT {uid(group)} AS group_id"],
        "run_group_attempt_current_executions": [f"SELECT {uid(slot)} AS slot_id"],
    }
    retry = _registry(RETRY_MIGRATION, "RETRY_TABLES")
    assert set(rows) == {table for table, _, _ in retry}
    for table, written in rows.items():
        for row in written:
            heard = await _subjects(session, table, row, retry)
            assert heard == {f"run_group_retry:{group}"}, (table, row)


async def test_every_retry_table_names_real_columns_and_has_its_triggers(
    session: AsyncSession,
) -> None:
    """A wrong column in a retry subject query would fail every write to that table, and
    an update fires only when a statement sets a watched column (`UPDATE OF`)."""
    for table, subjects, columns in _registry(RETRY_MIGRATION, "RETRY_TABLES"):
        await session.execute(
            sa.text(f"SELECT {', '.join(('1', *columns))} FROM {table} LIMIT 0")
        )
        await session.execute(
            sa.text(
                f"SELECT t.subject FROM (SELECT * FROM {table} LIMIT 0) AS r "
                f"CROSS JOIN LATERAL ({subjects}) AS t(subject)"
            )
        )
        rows = await session.execute(
            sa.text(
                "SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger "
                "WHERE tgrelid = CAST(:t AS regclass) "
                "AND tgname LIKE 'live_run_group_retry_%' ORDER BY tgname"
            ),
            {"t": table},
        )
        triggers = {name: definition.lower() for name, definition in rows.all()}
        assert "insert or delete" in triggers.pop("live_run_group_retry_write"), table
        if not columns:
            assert triggers == {}, table
            continue
        update = triggers.pop("live_run_group_retry_update")
        assert triggers == {}, table
        assert f"after update of {', '.join(columns)} on" in update, table
        assert set(re.findall(r"new\.(\w+)", update)) == set(columns), table


async def test_a_running_groups_routine_writes_leave_its_retry_state_alone(
    isolated_engine,
) -> None:
    """A run's stage, placement, a stockout and its stored row's cost wake the group's
    pages but not its retry state; its failure and the group's cancel wake both."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    async with factory() as seed:
        group = await _custom_run_group(seed, "owner")
        [read] = await _run_group_reads(seed, (group,))
    job = _job("owner")
    page, retry = f"run_group:{group.group_id}", f"run_group_retry:{group.group_id}"
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    async with (
        _heard(isolated_engine) as heard,
        isolated_engine.connect() as connection,
        AsyncSession(connection, expire_on_commit=False) as writer,
    ):
        # The job runs for the group: this connection's triggers read the shadow.
        await _shadow(
            writer,
            "run_group_jobs",
            "group_id uuid, job_id uuid",
            ((group.group_id, "uuid"), (job.job_id, "uuid")),
        )
        writer.add(job)
        await writer.commit()
        await writer.execute(update.values(status=RunStatus.RUNNING))
        await writer.commit()
        await _sent(writer, heard)
        routine = (
            update.values(started_at=sa.func.now()),
            update.values(wait_reason="capacity"),
            update.values(external_ref="batch/projects/p/jobs/j"),
            update.values(wait_reason=None, placement_held_at=sa.func.now()),
            sa.insert(RunGroupPlacementDecision).values(
                group_id=group.group_id,
                candidate_index=0,
                region="us-east1",
                machine_type="n2-standard-4",
            ),
            sa.update(RunGroupPlacementDecision)
            .where(RunGroupPlacementDecision.group_id == group.group_id)
            .values(candidate_index=1),
            sa.insert(GcpZoneStockout).values(
                zone="us-east1-b",
                machine_type="n2-standard-4",
                reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
            ),
        )
        for write in routine:
            await writer.execute(write)
            await writer.commit()
            sent = await _sent(writer, heard)
            assert page in sent and retry not in sent, write

        # A failure, then the group's cancel: each changes what retry state counts.
        await writer.execute(
            update.values(status=RunStatus.FAILED, finished_at=sa.func.now())
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count(retry) == 1
        await writer.execute(
            sa.update(RunGroup)
            .where(RunGroup.group_id == group.group_id)
            .values(cancel_requested_at=sa.func.now())
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count(retry) == 1

    # The stored row's own write (a cost or token tick moves its digest).
    async with _heard(isolated_engine) as heard, factory() as storer:
        stored = await storer.get(RunGroup, group.group_id)
        assert stored is not None
        await store_run_group(storer, stored, read)
        sent = await _sent(storer, heard)
        assert page in sent and retry not in sent


async def test_each_fact_retry_state_reads_wakes_it_when_written_alone(
    isolated_engine,
) -> None:
    """Each committed write that alone changes what retry state reads wakes it, down to
    a retry flag, a Harbor job row, a route, a reward, or a trial-page regrade."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    async with factory() as seed:
        group = await _custom_run_group(seed, "owner")
    job, trial_id, regrade_id = _job("owner"), uuid4(), uuid4()
    retry = f"run_group_retry:{group.group_id}"
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    reward = sa.update(TrialReward).where(TrialReward.trial_id == trial_id)
    writes = {
        "failure_retryable": update.values(failure_retryable=True),
        "retained_output_ref": update.values(retained_output_ref="cas://agent-output"),
        "jobs insert": sa.insert(Job).values(job_id=job.job_id, harbor_payload={}),
        "job_gateway_routes insert": sa.insert(JobGatewayRoute).values(
            job_id=job.job_id,
            gateway_id="https://gateway.example",
            key_alias=str(job.job_id),
            model="model",
            secret_ref=f"secret://gateway/{job.job_id}",
        ),
        "trials insert": sa.insert(Trial).values(
            trial_id=trial_id,
            job_id=job.job_id,
            trial_name="trial",
            task_name="task",
            agent_name="agent",
            harbor_payload={},
            credential_source=CredentialSource.BYO_API_KEY,
        ),
        "trials harbor_payload": sa.update(Trial)
        .where(Trial.trial_id == trial_id)
        .values(harbor_payload={"attempt_outcome": "failed"}),
        "trial_rewards insert": sa.insert(TrialReward).values(
            trial_id=trial_id, dimension="reward", value=1
        ),
        "trial_rewards status": reward.values(
            status="errored", value=None, error="judge died", kind="judge"
        ),
        "trial-page regrade insert": sa.insert(JobSubmission).values(
            job_id=regrade_id,
            kind="harbor_run",
            submitted_by="owner",
            status=RunStatus.PENDING,
            harbor_job_config={},
            retry_of_trial_id=trial_id,
        ),
        "trial-page regrade status": sa.update(JobSubmission)
        .where(JobSubmission.job_id == regrade_id)
        .values(status=RunStatus.SUCCEEDED),
        "trial_rewards delete": sa.delete(TrialReward).where(
            TrialReward.trial_id == trial_id
        ),
    }
    async with (
        _heard(isolated_engine) as heard,
        isolated_engine.connect() as connection,
        AsyncSession(connection, expire_on_commit=False) as writer,
    ):
        # The job runs for the group: this connection's triggers read the shadow.
        await _shadow(
            writer,
            "run_group_jobs",
            "group_id uuid, job_id uuid",
            ((group.group_id, "uuid"), (job.job_id, "uuid")),
        )
        writer.add(job)
        await writer.commit()
        await writer.execute(
            update.values(status=RunStatus.FAILED, finished_at=sa.func.now())
        )
        await writer.commit()
        await _sent(writer, heard)
        missed = []
        for fact, write in writes.items():
            await writer.execute(write)
            await writer.commit()
            if (await _sent(writer, heard)).count(retry) != 1:
                missed.append(fact)
        assert not missed, "; ".join(missed)


async def test_a_retry_state_subject_is_heard_by_whoever_may_read_its_group(
    session, users
) -> None:
    """`run_group_retry:` follows the group's own read rule."""
    mine = await _custom_run_group(session, users["contributor"])
    theirs = await _custom_run_group(session, users["reviewer"])
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    asked = [
        f"run_group_retry:{mine.group_id}",
        f"run_group_retry:{theirs.group_id}",
        "run_group_retry:not-a-uuid",
    ]
    assert await readable_subjects(session, viewer, asked) == {
        f"run_group_retry:{mine.group_id}"
    }


def test_a_run_lists_columns_are_ones_a_listed_row_hears() -> None:
    """`user_runs` narrows `job:` and `run_group:`, so a column it names that they miss
    would change a list while a row on it heard nothing."""
    live = {table: set(columns) for table, _select, columns in _live_tables()}
    for table, columns in _registry(USER_RUNS_MIGRATION, "USER_RUN_TABLES"):
        assert set(columns) <= live[table], table


async def test_a_job_that_is_no_run_leaves_run_lists_alone(isolated_engine) -> None:
    """A run list reads harbor runs only, so an image build stays silent throughout."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    job = _job("owner")
    job.kind = "image_build"
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    async with _heard(isolated_engine) as heard, factory() as writer:
        writer.add(job)
        await writer.commit()
        assert "user_runs:owner" not in await _sent(writer, heard)

        await writer.execute(update.values(finished_at=sa.func.now()))
        await writer.commit()
        assert "user_runs:owner" not in await _sent(writer, heard)

        await writer.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == job.job_id)
        )
        await writer.commit()
        assert "user_runs:owner" not in await _sent(writer, heard)


async def test_a_run_list_hears_a_group_appear_shrink_and_go(isolated_engine) -> None:
    """A settled group has no `run_group:` subscription, so a task deletion that shrinks
    it reaches an open list through `user_runs`, after its runs' own commit."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        group = await _custom_run_group(writer, "owner")
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(
            sa.update(RunGroup)
            .where(RunGroup.group_id == group.group_id)
            .values(selected_task_count=2, planned_trial_count=2)
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1

        await writer.execute(
            sa.delete(RunGroup).where(RunGroup.group_id == group.group_id)
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count("user_runs:owner") == 1


async def test_a_moved_stored_row_tells_the_pages_that_read_it(isolated_engine) -> None:
    """A page re-reads on the job's commit, before the pass moves the row, so the row's
    own write brings it the new numbers; a pass that changes nothing sends nothing."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        group = await _custom_run_group(writer, "owner")
        await _sent(writer, heard)
        [read] = await _run_group_reads(writer, (group,))

        await store_run_group(writer, group, read)
        sent = await _sent(writer, heard)
        assert sent.count(f"run_group:{group.group_id}") == 1
        assert sent.count("user_runs:owner") == 1

        await store_run_group(writer, group, read)
        assert await _sent(writer, heard) == []


async def test_deleting_a_source_wakes_its_owners_import_pages(isolated_engine):
    """A source's delete cascades to its imports after the source row is gone, so
    only the source's own row can still name the owner whose import pages wait."""
    from ge_api.db.tables import RepoImport, RepoSource

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        source = RepoSource(
            owner_id="owner",
            installation_id=1,
            github_repo_id=2,
            full_name="acme/evals",
            default_branch="main",
            github_user_id=3,
        )
        seed.add(source)
        await seed.flush()
        seed.add(RepoImport(source_id=source.source_id, commit_sha="a" * 40))
        await seed.commit()
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            await writer.execute(
                sa.delete(RepoSource).where(RepoSource.source_id == source.source_id)
            )
            await writer.commit()
        assert await asyncio.wait_for(heard.get(), timeout=5) == "repo_imports:owner"


async def _studio_owner_endpoint(factory, *, lease=None):
    """An owner and a Studio endpoint row they hold; `lease` is its load lease."""
    from ge_api.db.tables import ModelEndpoint
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        endpoint = ModelEndpoint(
            user_id="owner",
            label="Studio",
            access=EndpointAccess.RELAY,
            connector_secret_ref=f"file:{uuid4().hex}",
            status=EndpointStatus.PENDING,
            studio_load_expires_at=lease,
        )
        seed.add(endpoint)
        await seed.commit()
    return endpoint


async def test_a_loads_lease_clear_wakes_its_owners_page(isolated_engine):
    """The end of a load reaches the page by the lease write alone: nothing else sends
    it, so this write is its own guard."""
    from datetime import UTC, datetime, timedelta

    from ge_api.services import studio_control

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lease = datetime.now(UTC) + timedelta(minutes=5)
    endpoint = await _studio_owner_endpoint(factory, lease=lease)
    async with _heard(isolated_engine) as heard, factory() as writer:
        await studio_control._clear_lease(factory, endpoint.endpoint_id, lease)
        assert await _sent(writer, heard) == ["endpoints:owner"]


async def test_a_progress_read_sends_no_endpoints_notice(isolated_engine, monkeypatch):
    """A read of a load Studio reports as running answers the page and writes nothing,
    so it can never wake the page that asked and start a read-write-event loop."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from ge_api.services import studio_control
    from ge_core.adapters.studio_control import StudioLoadProgress, StudioStatus
    from ge_core.models.self_hosted import ServerKind

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    row = await _studio_owner_endpoint(factory)
    # The shape Studio writes mid-load (recorded OpenAPI, 2026-10-04): phase "mmap".
    running = StudioLoadProgress("mmap", bytes_loaded=50, bytes_total=100, fraction=0.5)
    monkeypatch.setattr(
        studio_control, "fetch_load_progress", AsyncMock(return_value=running)
    )
    monkeypatch.setattr(
        studio_control,
        "fetch_status",
        AsyncMock(return_value=StudioStatus(None, None, None, None)),
    )
    monkeypatch.setattr(studio_control, "_target", AsyncMock(return_value=object()))
    endpoint = SimpleNamespace(
        endpoint_id=row.endpoint_id,
        revoked_at=None,
        server_kind=ServerKind.UNSLOTH_STUDIO,
        studio_load_expires_at=None,
        models=[SimpleNamespace(gateway_alias="a", disappeared_at=None, model_id="m")],
    )
    jobs: dict = {}
    async with _heard(isolated_engine) as heard, factory() as writer:
        view = await studio_control.progress(
            None,  # type: ignore[arg-type]
            MagicMock(),
            MagicMock(),
            None,
            object(),  # type: ignore[arg-type]
            endpoint,  # type: ignore[arg-type]
            "a",
            jobs=jobs,
        )
        assert view.state == "loading"
        assert view.progress == running
        assert await _sent(writer, heard) == []
    assert jobs == {}


async def test_a_queued_analysis_is_heard_by_whoever_may_read_it(session, users):
    """A page waits on a queued analysis, so its subject follows the REST read rule
    rather than Zero's, which serves only ready, indexed analyses."""
    group = await _custom_run_group(session, OWNER)
    queued = await _analysis(session, group.group_id, status="queued")
    subject = f"analysis:{queued.analysis_id}"
    for who, expected in ((OWNER, {subject}), (STRANGER, set())):
        viewer = await DatabasePrincipalRepository.read_principal(session, who)
        assert viewer is not None
        assert await readable_subjects(session, viewer, [subject]) == expected


async def test_a_viewer_hears_only_subjects_they_may_read(session, users) -> None:
    """Own job, own id, the open kinds and an `open_id` kind's row id pass; another's
    job, id, an `open_id` subject with no or a malformed id, or junk drop."""
    mine, theirs = _job(users["contributor"]), _job(users["reviewer"])
    board = uuid4()
    session.add_all([mine, theirs])
    await session.flush()
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    allowed = await readable_subjects(
        session,
        viewer,
        [
            f"job:{mine.job_id}",
            f"job:{theirs.job_id}",
            f"job_stage:{mine.job_id}",
            f"job_stage:{theirs.job_id}",
            f"user:{users['contributor']}",
            f"user:{users['reviewer']}",
            f"user_runs:{users['contributor']}",
            f"user_runs:{users['reviewer']}",
            "scores",
            "pipelines",
            "community",
            f"leaderboard:{board}",
            "leaderboard",
            "leaderboard:not-a-uuid",
            "scores:extra",
            "job:not-a-uuid",
            "campaign:" + str(uuid4()),
            "nonsense",
        ],
    )
    assert allowed == {
        f"job:{mine.job_id}",
        f"job_stage:{mine.job_id}",
        f"user:{users['contributor']}",
        f"user_runs:{users['contributor']}",
        "scores",
        "pipelines",
        "community",
        f"leaderboard:{board}",
    }


async def test_the_hub_wakes_only_subscribers_and_resyncs_everyone() -> None:
    """A subject reaches its streams once per take; resync reaches every stream."""
    wakes = LiveWakes()
    with (
        wakes.subscribe(frozenset({"job:a"})) as a,
        wakes.subscribe(frozenset({"job:b"})) as b,
    ):
        wakes.receive(None, 0, LIVE_CHANNEL, "job:a")
        wakes.notify("job:a")
        assert a.wake.is_set() and not b.wake.is_set()
        assert a.take() == (["job:a"], False, False)
        assert a.take() == ([], False, False)
        wakes.resync()
        assert a.take() == ([], True, False) and b.take() == ([], True, False)
        wakes.wake_all()
        assert a.take() == ([], False, True) and b.take() == ([], False, True)
        assert a.take() == ([], False, False)
    assert wakes._by_subject == {} and wakes._timer is None


async def test_one_timer_serves_every_stream_and_stops_with_the_last(monkeypatch):
    """The heartbeat timer starts with the first stream and wakes them all."""
    monkeypatch.setattr(live_changes, "HEARTBEAT_SECONDS", 0)
    wakes = LiveWakes()
    with wakes.subscribe(frozenset({"job:a"})) as a:
        with wakes.subscribe(frozenset({"job:b"})) as b:
            timer = wakes._timer
            await asyncio.wait_for(asyncio.gather(a.wake.wait(), b.wake.wait()), 1)
            assert wakes._timer is timer
        assert wakes._timer is timer
    assert wakes._timer is None


async def test_the_stream_sends_ready_changes_resync_and_heartbeats(
    session, users, monkeypatch
) -> None:
    """Frames carry subject names only, and never a subject the viewer may not read."""
    mine, theirs = _job(users["contributor"]), _job(users["reviewer"])
    session.add_all([mine, theirs])
    await session.flush()
    monkeypatch.setattr(live_router, "BATCH_SECONDS", 0)
    wakes = LiveWakes()
    monkeypatch.setattr(live_router, "live_wakes", wakes)

    @asynccontextmanager
    async def factory():
        """Share the fixture transaction with the stream."""
        yield session

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/live/stream",
            "headers": [],
            "app": SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
        },
        receive=AsyncMock(return_value={"type": "http.request", "body": b""}),
    )
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    response = await live_router.stream_changes(
        request, viewer, s=[f"job:{mine.job_id}", f"job:{theirs.job_id}"]
    )
    frames = aiter(response.body_iterator)
    assert isinstance(frames, AsyncGenerator)
    assert await anext(frames) == f'event: ready\ndata: ["job:{mine.job_id}"]\n\n'
    wakes.notify(f"job:{theirs.job_id}")
    wakes.notify(f"job:{mine.job_id}")
    assert await anext(frames) == f'data: ["job:{mine.job_id}"]\n\n'
    wakes.resync()
    assert await anext(frames) == "event: resync\ndata: {}\n\n"
    wakes.wake_all()
    assert await anext(frames) == "event: heartbeat\ndata: {}\n\n"
    await frames.aclose()


async def test_a_reconnect_runs_its_callbacks_but_the_first_connect_does_not(
    monkeypatch,
) -> None:
    """Notices sent while LISTEN was down are lost, so a reconnect asks for a resync."""
    first, replacement = _FakeListenerConnection(), _FakeListenerConnection()
    outcomes = [first, replacement]

    async def connect(*_args, **_kwargs):
        """Hand out the next fake connection."""
        return outcomes.pop(0)

    monkeypatch.setattr(invalidation_module.asyncpg, "connect", connect)
    monkeypatch.setattr(invalidation_module, "TASK_SHARE_RECONNECT_DELAYS", (0,))
    resyncs: list[None] = []
    listener = TaskShareAuthorizationListener(
        "postgresql+asyncpg://ge:ge@localhost/ge",
        on_reconnect=(lambda: resyncs.append(None),),
    )
    await listener.start()
    assert resyncs == []
    first.terminate()
    await _wait_until(lambda: listener._connection is replacement)
    assert resyncs == [None]
    await listener.close()
